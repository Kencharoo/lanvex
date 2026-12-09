"""Preparing, approving and tracking configuration changes on servers.

A change moves through: prepared (with an exact preview) → approved → applied by the runner →
verified → confirmed, or rolled back. Nothing reaches a server before an administrator approves the
preview, and the runner (runner.py) is the only code that applies changes.
"""

import dataclasses
import difflib
import fnmatch
import ipaddress
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from lanvex.auth.models import User
from lanvex.changes.models import OPEN_STATUSES, ChangeStatus, ServerChange
from lanvex.changes.schemas import (
    AccessSettings,
    BrowserAddress,
    BrowserState,
    ChangeDetail,
    ChangeOut,
    ChangeRequest,
    ConnectionPath,
    HelperInstall,
    HelperStatus,
    LinkRequest,
    NetworksRequest,
    Preview,
    Readiness,
    parse_request,
)
from lanvex.core.config import Settings
from lanvex.core.errors import Conflict, NotFound, PermissionDenied, ValidationFailed
from lanvex.integrations.linux import helper, transport
from lanvex.integrations.linux.commands import HELPER_PATH, Cmd
from lanvex.integrations.linux.facts import HostFacts
from lanvex.integrations.linux.lanvex_netapply import HELPER_VERSION
from lanvex.servers.models import Server
from lanvex.servers.service import ServerService

# Interface settings, bridges and bonds.
SUPPORTED_STACKS = {"netplan-networkd", "netplan-networkmanager", "networkmanager", "ifupdown"}
# VLAN interfaces and DHCP.
NETWORK_STACKS = {"networkmanager", "netplan-networkmanager", "netplan-networkd", "ifupdown"}
# Servers Lanvex can change at all (interface settings, networks, or both).
CHANGE_STACKS = SUPPORTED_STACKS | NETWORK_STACKS
LANVEX_PROFILE = "lanvex-"
# Lanvex stops verifying, and stops taking a decision from the browser, this long before the server's
# own rollback deadline, so a confirmation never races the server's timer.
CONFIRM_MARGIN = timedelta(seconds=15)


def utcnow() -> datetime:
    return datetime.now(UTC)


def note(c: ServerChange, message: str, level: str = "info") -> None:
    """Append to a change's timeline. Reassigned so SQLAlchemy sees the JSONB change."""
    c.log = [*(c.log or []), {"at": utcnow().isoformat(), "level": level, "message": message[:1000]}]


def awaiting_browser(c: ServerChange) -> bool:
    b = c.browser or {}
    return c.status == ChangeStatus.VERIFYING and bool(b.get("waiting_since")) and not b.get("decision")


def to_out(c: ServerChange) -> ChangeOut:
    return ChangeOut(
        id=c.id,
        number=c.number,
        server_id=c.server_id,
        server_name=c.server_name,
        interface=c.interface,
        summary=c.summary,
        status=c.status,
        requested_by=c.requested_by_name,
        created_at=c.created_at,
        approved_by=c.approved_by_name,
        approved_at=c.approved_at,
        started_at=c.started_at,
        finished_at=c.finished_at,
        outcome=c.outcome,
        awaiting_browser=awaiting_browser(c),
    )


def approve_blocker(c: ServerChange, user: User, settings: Settings) -> str | None:
    if c.status != ChangeStatus.PENDING_APPROVAL:
        return None
    if not settings.automation_enabled:
        return "Changes are turned off for this Lanvex installation."
    if settings.changes_require_second_admin and c.requested_by_id == user.id:
        return "Another administrator has to approve changes you prepared."
    return None


def to_detail(
    c: ServerChange, user: User, settings: Settings, your_address: BrowserAddress | None = None
) -> ChangeDetail:
    admin = user.role == "admin"
    blocker = approve_blocker(c, user, settings)
    preview = None
    if c.preview:
        preview = Preview.model_validate(
            {
                **c.preview,
                "files": [
                    {k: f.get(k, "") for k in ("path", "label", "diff", "before", "after")}
                    for f in c.preview.get("files", [])
                ],
            }
        )
    return ChangeDetail(
        **to_out(c).model_dump(),
        kind=c.kind,
        request=parse_request(c.kind, c.request),
        before=c.before,
        preview=preview,
        rollback_seconds=c.rollback_seconds,
        deadline_at=c.deadline_at,
        checks=c.checks or [],
        log=c.log or [],
        can_approve=admin and c.status == ChangeStatus.PENDING_APPROVAL and blocker is None,
        approve_blocker=blocker,
        can_cancel=admin and c.status in (ChangeStatus.PENDING_APPROVAL, ChangeStatus.APPROVED),
        can_recheck=admin and c.status == ChangeStatus.NEEDS_ATTENTION,
        confirm_in_browser=c.confirm_in_browser,
        browser=BrowserState.model_validate(c.browser) if c.browser else None,
        can_decide=admin and awaiting_browser(c),
        your_address=your_address,
    )


def summarize(r: ChangeRequest) -> str:
    if r.method == "dhcp":
        parts = ["DHCP"]
    else:
        parts = ["static " + ", ".join(r.addresses), f"gateway {r.gateway}" if r.gateway else "no gateway"]
    if not r.changes_dns:
        parts.append("DNS unchanged")
    else:
        parts.append(("DNS " + ", ".join(r.dns_servers or [])) if r.dns_servers else "no DNS servers")
        if r.dns_search:
            parts.append("search " + ", ".join(r.dns_search))
    if r.ipv6 is not None:
        if r.ipv6.method == "static":
            parts.append(
                "IPv6 static "
                + ", ".join(r.ipv6.addresses)
                + (f" gateway {r.ipv6.gateway}" if r.ipv6.gateway else " no gateway")
            )
        else:
            parts.append("IPv6 automatic" if r.ipv6.method == "auto" else "IPv6 link-local only")
    if r.routes is not None:
        parts.append(
            ("routes " + ", ".join(f"{x.to} via {x.via}" for x in r.routes))
            if r.routes
            else "no static routes"
        )
    return (f"{r.interface}: " + " · ".join(parts))[:500]


VPN_KINDS = {"wireguard", "tun", "tap", "gre", "gretap", "ipip", "sit", "vxlan", "geneve", "ip6tnl"}
VPN_PREFIXES = ("tailscale", "wg", "tun", "tap", "zt", "nebula", "ppp", "ipsec", "vti")


def is_vpn(iface: Any) -> bool:
    """A VPN or tunnel interface (Tailscale, WireGuard, ZeroTier, OpenVPN, GRE…)."""
    return (iface.kind or "") in VPN_KINDS or iface.name.startswith(VPN_PREFIXES)


def lanvex_vlans(facts: HostFacts) -> list[dict[str, Any]]:
    """The VLAN interfaces Lanvex manages on the server, as last read."""
    return sorted(
        (
            {
                "name": i.name,
                "parent": i.parent,
                "id": i.vlan_id,
                "addresses": [a.address for a in i.addresses if a.family == 4 and not a.dynamic],
            }
            for i in facts.interfaces
            if facts.lanvex_owned(i)
        ),
        key=lambda v: v["name"],
    )


def _covers(port: str, number: int, proto: str = "tcp") -> bool:
    ports, p = port.split("/")
    first, _, last = ports.partition("-")
    return p == proto and int(first) <= number <= int(last or first)


async def check_ssh_kept(s: Server, rules: dict[str, Any], addresses: dict[str, list[str]]) -> None:
    """Lanvex signs in over SSH: a Lanvex network that carries that connection keeps SSH to the server.
    rules: network -> its access settings."""
    mgmt = set(await transport.resolve(s.address)) | ({s.verify_address} if s.verify_address else set())
    ssh = s.port or 22
    for name, rule in rules.items():
        on_it = mgmt & {str(ipaddress.ip_interface(a).ip) for a in addresses.get(name, [])}
        if on_it and not any(_covers(p, ssh) for p in rule.services):
            raise ValidationFailed(
                f"Lanvex connects to {s.name} over SSH at {', '.join(sorted(on_it))}, on {name}. Allow "
                f"{ssh}/tcp on the server for {name}, or Lanvex loses its connection.",
                fields={"services": [f"{ssh}/tcp is needed."]},
            )


def _access_text(rule: Any) -> str:
    parts = (["Internet"] if rule.internet else []) + [
        d.network + (f" ({', '.join(d.ports)})" if d.ports else "") for d in rule.destinations
    ]
    if rule.services:
        parts.append("server " + ", ".join(rule.services))
    if rule.dns_filter is not None:
        parts.append(f"DNS filter ({len(rule.dns_filter.block)} blocked)")
    return f"{rule.interface}: " + (", ".join(parts) or "DHCP and DNS only")


def summarize_link(r: LinkRequest, before: dict[str, Any]) -> str:
    if r.action == "remove":
        return f"Remove {before.get('type') or 'bridge or bond'} {r.name} ({', '.join(before.get('members') or [])})"
    what = f"{r.type} {r.name} of {', '.join(r.members)}"
    if r.type == "bond":
        what += f", {r.mode}"
    if r.ip_from:
        what += f": the IP settings of {r.ip_from}"
    elif r.method == "static":
        what += ": static " + ", ".join(r.addresses) + (f" gateway {r.gateway}" if r.gateway else "")
    elif r.method == "dhcp":
        what += ": DHCP"
    else:
        what += ": no address"
    return ("New " + what)[:500]


def summarize_networks(r: NetworksRequest, before: list[dict[str, Any]]) -> str:
    have = {v["name"]: v for v in before}
    parts = []
    for v in r.vlans:
        old = have.get(v.name)
        label = f"{v.name} (VLAN {v.id} on {v.parent}, {', '.join(v.addresses)})"
        if old is None:
            parts.append("add " + label)
        elif (old["parent"], old["id"], sorted(old["addresses"])) != (v.parent, v.id, sorted(v.addresses)):
            parts.append("change " + label)
    parts += [f"remove {name}" for name in sorted(set(have) - {v.name for v in r.vlans})]
    if r.dhcp is None:
        parts.append("DHCP unchanged")
    elif not r.dhcp.pools:
        parts.append("no DHCP")
    else:
        fixed = sum(len(p.reservations) for p in r.dhcp.pools)
        parts.append(
            "DHCP on "
            + ", ".join(p.interface for p in r.dhcp.pools)
            + (f" ({fixed} fixed address{'' if fixed == 1 else 'es'})" if fixed else "")
        )
    if r.access is not None and r.access.rules:
        parts.append("access " + "; ".join(_access_text(x) for x in r.access.rules))
    if r.takeover:
        parts.insert(0, "take over from Netzverwaltung")
    return ("Networks: " + " · ".join(parts or ["no VLAN interfaces"]))[:500]


def interface_state(facts: HostFacts, name: str) -> dict[str, Any] | None:
    """The interface's IPv4 settings as last read, in the shape of a change request."""
    iface = next((i for i in facts.interfaces if i.name == name), None)
    if iface is None:
        return None
    static = [a.address for a in iface.addresses if a.family == 4 and not a.dynamic]
    dynamic = [a.address for a in iface.addresses if a.family == 4 and a.dynamic]
    gateways = [r.gateway for r in facts.routes if r.is_default and r.family == 4 and r.interface == name]
    scope = next((x for x in (facts.dns.resolved or []) if x.scope == name), None)
    servers = [s for s in (scope.servers if scope else []) if ":" not in s]
    v6 = [a for a in iface.addresses if a.family == 6 and a.scope != "link"]
    v6_static = [a.address for a in v6 if not a.dynamic]
    v6_dynamic = [a.address for a in v6 if a.dynamic]
    v6_gateways = [r.gateway for r in facts.routes if r.is_default and r.family == 6 and r.interface == name]
    return {
        "method": "dhcp" if dynamic and not static else "static",
        "addresses": static,
        "dynamic_addresses": dynamic,
        "gateway": gateways[0] if gateways else None,
        "dns_servers": servers,
        "dns_search": [d for d in (scope.domains if scope else []) if d != "~."],
        "dns_known": scope is not None,
        "kind": iface.kind,
        "managed_by": iface.managed_by,
        "master": iface.master,
        "ipv6": {
            "method": "static" if v6_static else ("auto" if v6_dynamic else "link-local"),
            "addresses": v6_static,
            "dynamic_addresses": v6_dynamic,
            "gateway": v6_gateways[0] if v6_gateways else None,
        },
        # Static routes through a next hop: set in the configuration (static) or by hand (boot).
        "routes": [
            {"to": r.destination, "via": r.gateway, "metric": r.metric}
            for r in facts.routes
            if r.interface == name
            and not r.is_default
            and r.gateway
            and r.protocol in ("static", "boot")
            and r.type in (None, "unicast")
        ],
    }


def unified_diff(before: str, after: str, path: str) -> str:
    return "".join(
        difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            f"{path} (now)",
            f"{path} (after)",
        )
    )


class ChangeService:
    def __init__(self, db: AsyncSession, settings: Settings, servers: ServerService):
        self.db = db
        self.settings = settings
        self.servers = servers

    # ---- lookups -----------------------------------------------------------------------------------

    async def get(self, change_id: uuid.UUID) -> ServerChange:
        c = await self.db.get(ServerChange, change_id)
        if c is None:
            raise NotFound("Change not found.")
        return c

    async def query(
        self,
        server_id: uuid.UUID | None = None,
        status: ChangeStatus | None = None,
        limit: int = 100,
        *,
        open_only: bool = False,
    ) -> list[ServerChange]:
        stmt = select(ServerChange).order_by(ServerChange.created_at.desc()).limit(limit)
        if server_id:
            stmt = stmt.where(ServerChange.server_id == server_id)
        if status:
            stmt = stmt.where(ServerChange.status == status)
        if open_only:
            stmt = stmt.where(ServerChange.status.in_(OPEN_STATUSES))
        return list((await self.db.scalars(stmt)).all())

    async def open_change(self, server_id: uuid.UUID) -> ServerChange | None:
        return await self.db.scalar(
            select(ServerChange).where(
                ServerChange.server_id == server_id, ServerChange.status.in_(OPEN_STATUSES)
            )
        )

    # ---- readiness ---------------------------------------------------------------------------------

    async def readiness(self, s: Server) -> Readiness:
        _, facts = await self.servers.latest_facts(s.id)
        stack_key = facts.stack.key if facts else None
        supported = (stack_key in CHANGE_STACKS) if facts else None
        blockers: list[str] = []
        if not self.settings.automation_enabled:
            blockers.append(
                "Changes are turned off for this Lanvex installation. An administrator of the Lanvex "
                "server enables them with LANVEX_AUTOMATION_ENABLED=true."
            )
        if facts is None:
            blockers.append("Read the server first, so Lanvex knows how its network is managed.")
        elif not supported:
            blockers.append(
                f"This server's network is managed by {facts.stack.primary}. Lanvex can change servers "
                "that use netplan, NetworkManager or ifupdown."
            )
        if s.helper_state != "ok":
            blockers.append(
                s.helper_message
                if s.helper_state
                else "The change helper has not been checked on this server yet."
            )
        if not s.changes_enabled:
            blockers.append("Changes are not enabled for this server.")
        path = await self.connection(s, facts) if facts else None
        if path is not None and not path.interfaces and not s.confirm_in_browser:
            if not s.verify_address:
                blockers.append(
                    f"Lanvex reaches {s.name} at {s.address}, which is not an address of any of its interfaces "
                    "(port forwarding, NAT, or Lanvex running on this same server, for example through "
                    "host.containers.internal). Lanvex then cannot tell which interface its connection uses, and "
                    "signing in again after a change would not show that the server is still reachable on its "
                    "network. In the server's settings, set a verification address (one of its own addresses that "
                    "Lanvex reaches directly), or, if Lanvex runs on this server, let your browser confirm changes."
                )
            elif not path.verify_interfaces:
                blockers.append(
                    f"The verification address {s.verify_address} is not an address of {s.name} as of its last "
                    "read. Enter one of the server's own addresses, or read the server again."
                )
        open_change = await self.open_change(s.id)
        return Readiness(
            automation_enabled=self.settings.automation_enabled,
            changes_enabled=s.changes_enabled,
            stack_key=stack_key,
            stack_label=facts.stack.primary if facts else None,
            stack_supported=supported,
            interface_changes=(stack_key in SUPPORTED_STACKS) if facts else None,
            helper=HelperStatus(
                state=s.helper_state or "unknown",  # type: ignore[arg-type]
                version=s.helper_version,
                expected_version=HELPER_VERSION,
                message=s.helper_message,
                checked_at=s.helper_checked_at,
            ),
            helper_path=HELPER_PATH,
            helper_sha256=helper.sha256(),
            ready=not blockers,
            blockers=blockers,
            rollback_seconds=self.settings.change_rollback_seconds,
            second_admin_required=self.settings.changes_require_second_admin,
            open_change=to_out(open_change) if open_change else None,
            links=await self.links(s, facts),
            connection=path,
            protected_interfaces=list(s.protected_interfaces or []),
            confirm_in_browser=s.confirm_in_browser,
        )

    async def connection(self, s: Server, facts: HostFacts) -> ConnectionPath:
        """Which of the server's interfaces carry the address Lanvex connects to, and the verification
        address. Loopback does not count: an address forwarded to the server's loopback (Lanvex in a
        container on the same host) says nothing about its network."""
        own: dict[str, set[str]] = {}
        for i in facts.interfaces:
            for a in i.addresses:
                ip = ipaddress.ip_interface(a.address).ip
                if not ip.is_loopback:
                    own.setdefault(str(ip), set()).add(i.name)
        try:
            connect = await transport.resolve(s.address)
        except transport.SSHError:
            connect = []

        def on(addresses: list[str]) -> list[str]:
            return sorted({name for a in addresses for name in own.get(a, set())})

        return ConnectionPath(
            address=s.address,
            interfaces=on(connect),
            verify_address=s.verify_address,
            verify_interfaces=on([s.verify_address]) if s.verify_address else [],
        )

    def verify_target(self, target: transport.Target, s: Server) -> transport.Target | None:
        """The same credentials and pinned host key, at the server's verification address."""
        if not s.verify_address:
            return None
        return dataclasses.replace(target, address=s.verify_address)

    def _record_helper(self, s: Server, state: str, message: str, version: int | None = None) -> None:
        s.helper_state, s.helper_message = state, message[:500]
        s.helper_version, s.helper_checked_at = version, utcnow()

    async def check_helper(self, s: Server) -> Readiness:
        target = await self.servers.target_for(s)
        try:
            async with transport.connect(target, self.settings.ssh_connect_timeout_seconds) as conn:
                data = await helper.call(conn, Cmd.HELPER_VERSION)
        except helper.HelperUnavailable as e:
            self._record_helper(s, e.code, e.message)
        except helper.HelperRefused as e:
            self._record_helper(s, "error", e.message)
        else:
            state, message = helper.helper_version_state(data)
            self._record_helper(s, state, message, data.get("version"))
        await self.db.flush()
        return await self.readiness(s)

    async def upload_helper(self, s: Server) -> HelperInstall:
        target = await self.servers.target_for(s)
        async with transport.connect(target, self.settings.ssh_connect_timeout_seconds) as conn:
            path = await transport.upload(
                conn, helper.UPLOAD_NAME, helper.source(), self.settings.ssh_command_timeout_seconds
            )
        return HelperInstall(
            path=path, sha256=helper.sha256(), commands=helper.install_commands(path, s.username)
        )

    async def set_enabled(self, s: Server, enabled: bool) -> None:
        if enabled and not self.settings.automation_enabled:
            raise Conflict(
                "Changes are turned off for this Lanvex installation (LANVEX_AUTOMATION_ENABLED).",
                code="automation_disabled",
            )
        if not enabled and await self.open_change(s.id):
            raise Conflict("Finish or cancel the open change for this server first.")
        s.changes_enabled = enabled

    # ---- preparing --------------------------------------------------------------------------------

    async def prepare(
        self,
        s: Server,
        req: ChangeRequest | NetworksRequest | LinkRequest,
        user: User,
        notes: list[str] | None = None,
    ) -> ServerChange:
        """notes: warnings the caller found, shown in the preview first."""
        readiness = await self.readiness(s)
        if readiness.open_change:
            raise Conflict(
                f"Change #{readiness.open_change.number} for this server is still open. Finish or cancel it first."
            )
        if not readiness.ready:
            raise Conflict(" ".join(readiness.blockers), code="changes_not_ready")

        # Plan against the server as it is now, not as it was last read.
        snap = await self.servers.collect(s, user)
        await self.db.commit()  # the read is real data even if preparing the change fails below
        if snap.status != "ok" or not snap.facts:
            raise Conflict(f"Lanvex could not read the server: {snap.message}")
        facts = HostFacts.model_validate(snap.facts)
        if facts.stack.key not in CHANGE_STACKS:
            raise Conflict(f"Lanvex cannot change servers managed by {facts.stack.primary}.")
        before: dict[str, Any]
        if isinstance(req, NetworksRequest):
            before, warnings = await self._prepare_networks(s, req, facts)
            warnings = [*(notes or []), *warnings]
            summary = summarize_networks(req, before["vlans"])
        elif isinstance(req, LinkRequest):
            before, warnings = await self._prepare_link(s, req, facts)
            summary = summarize_link(req, before)
        else:
            before, warnings = await self._prepare_interface(s, req, facts)
            summary = summarize(req)
        if s.confirm_in_browser:
            warnings.append(
                f"You confirm this change in your browser. After it is applied and checked, keep its page open and "
                f"choose Keep within {self.settings.change_rollback_seconds} seconds of the start; if this browser "
                "cannot reach Lanvex any more, the server restores its previous configuration by itself."
            )
        unresolved = await self.db.scalar(
            select(ServerChange.number)
            .where(ServerChange.server_id == s.id, ServerChange.status == ChangeStatus.NEEDS_ATTENTION)
            .order_by(ServerChange.created_at.desc())
            .limit(1)
        )
        if unresolved is not None:
            warnings.insert(
                0,
                f"Change #{unresolved} needs attention: Lanvex does not know whether it is in place. "
                "Check it first; this preview shows the server as it is now.",
            )

        target = await self.servers.target_for(s)
        direct = self.verify_target(target, s)
        if direct is not None:
            try:
                async with transport.connect(direct, self.settings.ssh_connect_timeout_seconds):
                    pass
            except transport.SSHError as e:
                raise Conflict(
                    f"Lanvex cannot reach {s.name} at its verification address {s.verify_address}: {e.message} "
                    "It only changes a server it can check on one of the server's own addresses afterwards. If Lanvex runs "
                    "on this server itself, it cannot do that: let your browser confirm changes instead (in the server's "
                    "settings, without a verification address), or run Lanvex on another machine.",
                    code="cannot_verify",
                ) from e
        try:
            async with transport.connect(target, self.settings.ssh_connect_timeout_seconds) as conn:
                plan = await helper.call(conn, Cmd.HELPER_PLAN, req.helper_payload())
        except helper.HelperRefused as e:
            if e.code == "no_change":
                raise ValidationFailed(
                    "The server already has exactly these VLAN interfaces and DHCP pools. Nothing to change."
                    if isinstance(req, NetworksRequest)
                    else "This is already the interface's configuration. Nothing to change.",
                    code="no_change",
                ) from e
            raise ValidationFailed(f"The server cannot make this change: {e.message}", code=e.code) from e
        except helper.HelperUnavailable as e:
            self._record_helper(s, e.code, e.message)
            await self.db.commit()
            raise

        files = [
            {**f, "diff": unified_diff(f["before"], f["after"], f["path"])} for f in plan.get("files", [])
        ]
        c = ServerChange(
            server_id=s.id,
            server_name=s.name,
            kind=req.kind,
            interface=req.interface,
            summary=summary,
            request=req.model_dump(mode="json"),
            before=before,
            preview={
                "backend": plan["backend"],
                "files": files,
                "commands": plan.get("commands", []),
                "warnings": warnings + list(plan.get("warnings", [])),
            },
            status=ChangeStatus.PENDING_APPROVAL,
            rollback_seconds=self.settings.change_rollback_seconds,
            confirm_in_browser=s.confirm_in_browser,
            requested_by_id=user.id,
            requested_by_name=user.username,
            log=[],
        )
        note(c, f"Prepared by {user.username}. Nothing has been changed on the server.")
        self.db.add(c)
        try:
            await self.db.flush()
        except IntegrityError as e:  # another change was prepared at the same moment
            await self.db.rollback()
            raise Conflict("Another change for this server was prepared at the same time.") from e
        return c

    async def links(self, s: Server, facts: HostFacts | None = None) -> list[dict[str, Any]]:
        """Bridges and bonds Lanvex created on the server: by its own link changes that succeeded, not
        removed since, and (when a read is at hand) still there."""
        rows = (
            await self.db.scalars(
                select(ServerChange)
                .where(
                    ServerChange.server_id == s.id,
                    ServerChange.kind == "link",
                    ServerChange.status == ChangeStatus.SUCCEEDED,
                )
                .order_by(ServerChange.created_at)
            )
        ).all()
        out: dict[str, dict[str, Any]] = {}
        for c in rows:
            r = c.request
            if r.get("action") == "remove":
                out.pop(r["name"], None)
            else:
                out[r["name"]] = {
                    k: r.get(k) for k in ("name", "type", "members", "mode", "method", "addresses")
                }
        present = {i.name for i in facts.interfaces} if facts else None
        return [v for k, v in sorted(out.items()) if present is None or k in present]

    async def _prepare_link(
        self, s: Server, req: LinkRequest, facts: HostFacts
    ) -> tuple[dict[str, Any], list[str]]:
        """Lanvex's own rules for bridges and bonds, on top of the helper's: members are free interfaces,
        never the one Lanvex connects through."""
        if facts.stack.key not in SUPPORTED_STACKS:
            raise Conflict(
                f"{s.name}'s network is managed by {facts.stack.primary}. Lanvex creates bridges and bonds on servers "
                "that use netplan, NetworkManager or ifupdown.",
                code="unsupported_stack",
            )
        present = {i.name: i for i in facts.interfaces}
        if req.action == "remove":
            ours = {x["name"]: x for x in await self.links(s, facts)}
            if req.name not in ours:
                raise ValidationFailed(
                    f"{req.name} is not a bridge or bond Lanvex created on {s.name}.",
                    fields={"name": ["Not Lanvex's."]},
                )
            link = ours[req.name]
            mgmt = set(await transport.resolve(s.address)) | (
                {s.verify_address} if s.verify_address else set()
            )
            on = mgmt & {a.address.split("/")[0] for a in present[req.name].addresses}
            if on:
                raise ValidationFailed(
                    f"Lanvex connects to {s.name} at {', '.join(sorted(on))}, which is on {req.name}. It cannot remove it.",
                    fields={"name": ["Carries Lanvex's connection."]},
                )
            users = sorted(i.name for i in facts.interfaces if i.parent == req.name and i.kind == "vlan")
            if users:
                raise ValidationFailed(
                    f"{', '.join(users)} {'is' if len(users) == 1 else 'are'} on {req.name}. Remove "
                    + ("it" if len(users) == 1 else "them")
                    + " first.",
                    fields={"name": ["In use."]},
                )
            return link, [f"Everything using {req.name} loses its connection."]
        if req.name in present:
            raise ValidationFailed(
                f"{s.name} already has an interface {req.name}.", fields={"name": ["Taken."]}
            )
        mgmt = set(await transport.resolve(s.address)) | ({s.verify_address} if s.verify_address else set())
        for m in req.members:
            i = present.get(m)
            if i is None:
                raise ValidationFailed(f"{s.name} has no interface {m}.", fields={"members": [f"No {m}."]})
            guard = self._protected(s, m)
            if guard is not None:
                raise ValidationFailed(
                    f"{m} is protected on {s.name} ({guard}).", fields={"members": [f"{m} is protected."]}
                )
            if i.kind not in ("ethernet", "veth") or i.master:
                raise ValidationFailed(
                    f"{m} cannot become a member: only Ethernet interfaces that are in no other bridge or bond.",
                    fields={"members": [f"{m} is not free."]},
                )
            vlans = sorted(x.name for x in facts.interfaces if x.parent == m and x.kind == "vlan")
            if vlans:
                raise ValidationFailed(
                    f"{m} carries {', '.join(vlans)}.", fields={"members": [f"{m} carries VLANs."]}
                )
            # The member whose settings the link takes over keeps its addresses until they move with it.
            used = [] if m == req.ip_from else [a.address for a in i.addresses if a.scope != "link"]
            if mgmt & {a.split("/")[0] for a in used}:
                raise ValidationFailed(
                    f"Lanvex connects to {s.name} through {m}. It does not become a member.",
                    fields={"members": [f"{m} carries Lanvex's connection."]},
                )
            if used:
                raise ValidationFailed(
                    f"{m} has addresses ({', '.join(used)}). Only interfaces without addresses become members, "
                    "apart from the one whose IP settings the bridge or bond takes over.",
                    fields={"members": [f"{m} has addresses."]},
                )
        warnings = []
        if req.ip_from:
            source = present[req.ip_from]
            if not any(a.scope != "link" for a in source.addresses):
                raise ValidationFailed(
                    f"{req.ip_from} has no addresses to move.",
                    fields={"members": [f"{req.ip_from} has no addresses."]},
                )
            if mgmt & {a.address.split("/")[0] for a in source.addresses}:
                warnings.append(
                    f"Lanvex's connection to {s.name} moves from {req.ip_from} to {req.name}. If the server cannot "
                    "be reached afterwards, it restores its configuration itself."
                )
        if req.method == "dhcp":
            warnings.append(
                f"{req.name} asks for an address by DHCP; the check waits up to 45 seconds for one."
            )
        if req.gateway:
            warnings.append(f"{req.name} gets a default gateway: {req.gateway}.")
        return {"members": req.members}, warnings

    def _protected(self, s: Server, name: str) -> str | None:
        return next((p for p in s.protected_interfaces or [] if fnmatch.fnmatchcase(name, p)), None)

    async def _prepare_interface(
        self, s: Server, req: ChangeRequest, facts: HostFacts
    ) -> tuple[dict[str, Any], list[str]]:
        if facts.stack.key not in SUPPORTED_STACKS:
            raise Conflict(
                f"{s.name}'s network is managed by {facts.stack.primary}. Lanvex changes interface settings on servers "
                "that use netplan, NetworkManager or ifupdown.",
                code="unsupported_stack",
            )
        if any(facts.lanvex_owned(i) for i in facts.interfaces if i.name == req.interface):
            raise ValidationFailed(
                f"{req.interface} is one of the VLAN interfaces Lanvex manages on {s.name}. Change its address in "
                "the server's Networks section.",
                fields={"interface": ["A Lanvex network."]},
            )
        guard = self._protected(s, req.interface)
        if guard is not None:
            raise ValidationFailed(
                f"{req.interface} is protected on {s.name} ({guard}): another tool manages it. Change it there, "
                "or remove it from the server's protected interfaces.",
                fields={"interface": ["Protected."]},
            )
        before = interface_state(facts, req.interface)
        if before is None:
            raise ValidationFailed(
                f"{s.name} has no interface {req.interface}.", fields={"interface": ["Not on the server."]}
            )
        if before["kind"] == "loopback" or before["master"]:
            raise ValidationFailed(
                f"{req.interface} is a loopback interface or part of a bridge or bond and cannot be changed.",
                fields={"interface": ["Not changeable."]},
            )
        return before, await self._safety(s, req, before)

    async def _prepare_networks(
        self, s: Server, req: NetworksRequest, facts: HostFacts
    ) -> tuple[dict[str, Any], list[str]]:
        """Lanvex's own rules for VLAN interfaces, on top of the helper's."""
        if facts.stack.key not in NETWORK_STACKS:
            raise Conflict(
                f"{s.name}'s network is managed by {facts.stack.primary}. Lanvex creates VLAN interfaces and serves DHCP "
                "on servers whose network NetworkManager, netplan or ifupdown manages.",
                code="unsupported_stack",
            )
        ours = lanvex_vlans(facts)
        mine = {v["name"] for v in ours}
        present = {i.name: i for i in facts.interfaces}
        for v in req.vlans:
            guard = self._protected(s, v.name)
            if guard is not None:
                raise ValidationFailed(
                    f"{v.name} is protected on {s.name} ({guard}): another tool manages interfaces with this name. "
                    "Choose another name for the Lanvex network.",
                    fields={"vlans": [f"{v.name} is protected."]},
                )
            if v.name in present and v.name not in mine and req.takeover is None:
                raise ValidationFailed(
                    f"{v.name} already exists on {s.name} and was not created by Lanvex. Lanvex does not change it.",
                    fields={"vlans": [f"{v.name} exists."]},
                )
            if v.parent not in present:
                raise ValidationFailed(
                    f"{s.name} has no interface {v.parent} for VLAN {v.id}.",
                    fields={"vlans": [f"No {v.parent}."]},
                )
        # Never cut the connection Lanvex relies on: a Lanvex VLAN carrying it must stay with that address.
        mgmt = set(await transport.resolve(s.address)) | ({s.verify_address} if s.verify_address else set())
        wanted = {v.name: {a.split("/")[0] for a in v.addresses} for v in req.vlans}
        for v in ours:
            carried = mgmt & {a.split("/")[0] for a in v["addresses"]}
            if carried and not carried <= wanted.get(v["name"], set()):
                raise ValidationFailed(
                    f"Lanvex connects to {s.name} at {', '.join(sorted(carried))}, which is on {v['name']}. Keep that "
                    "VLAN interface and its address, or Lanvex loses the connection.",
                    fields={"vlans": [f"{v['name']} carries Lanvex's connection."]},
                )
        if req.access is not None:
            given = {r.interface: r for r in req.access.rules}
            await check_ssh_kept(
                s,
                {v.name: given.get(v.name) or AccessSettings() for v in req.vlans},
                {v.name: v.addresses for v in req.vlans},
            )
        warnings = [
            f"Removing {name} disconnects every device on that network from {s.name}."
            for name in sorted(mine - set(wanted))
        ]
        if req.dhcp is not None:
            ruled = (
                {r.interface for r in req.access.rules if not r.is_default}
                if req.access is not None
                # as last applied: the server lists non-default rules only
                else {str(r.get("interface")) for r in facts.lanvex_access}
            )
            bare = sorted(p.interface for p in req.dhcp.pools if p.interface not in ruled)
            if bare:
                warnings.append(
                    f"Devices on {', '.join(bare)} reach only this server's DHCP and DNS: Lanvex Core documents no "
                    "access rules for " + ("it." if len(bare) == 1 else "them.")
                )
        return {"vlans": ours, "dhcp": None, "access": facts.lanvex_access}, warnings

    async def _safety(self, s: Server, req: ChangeRequest, before: dict[str, Any]) -> list[str]:
        """Lanvex's own rules on top of the helper's: never cut the connection it relies on."""
        warnings: list[str] = []
        mgmt = set(await transport.resolve(s.address))
        if s.verify_address:
            mgmt.add(s.verify_address)
        current = {a.split("/")[0] for a in before["addresses"] + before["dynamic_addresses"]}
        on_iface = sorted(mgmt & current)
        if on_iface:
            keep = {a.split("/")[0] for a in req.addresses}
            if req.method == "dhcp" or not set(on_iface) <= keep:
                raise ValidationFailed(
                    f"Lanvex connects to {s.name} at {', '.join(on_iface)}, which is on {req.interface}. "
                    "Keep that address as a static address, or Lanvex loses the connection. To move the "
                    "server: add the new address, change the server's address in Lanvex, then remove "
                    "the old one.",
                    fields={"addresses": [f"Must include {', '.join(on_iface)}."]},
                )
        b6 = before.get("ipv6") or {
            "method": "link-local",
            "addresses": [],
            "dynamic_addresses": [],
            "gateway": None,
        }
        current6 = {str(ipaddress.ip_interface(a).ip) for a in b6["addresses"] + b6["dynamic_addresses"]}
        on_iface6 = sorted(mgmt & current6)
        if on_iface6 and req.ipv6 is not None:
            keep6 = {str(ipaddress.ip_interface(a).ip) for a in req.ipv6.addresses}
            if req.ipv6.method != "static" or not set(on_iface6) <= keep6:
                raise ValidationFailed(
                    f"Lanvex connects to {s.name} at {', '.join(on_iface6)}, which is on {req.interface}. "
                    "Keep that address as a static IPv6 address, or Lanvex loses the connection.",
                    fields={"ipv6": [f"Must include {', '.join(on_iface6)}."]},
                )
        on_iface = on_iface + on_iface6
        if on_iface:
            warnings.append(
                f"Lanvex reaches {s.name} through {req.interface}. If the change breaks that connection, the "
                f"server restores its previous configuration after {self.settings.change_rollback_seconds} seconds."
            )
        if req.method == "static" and req.gateway != before["gateway"]:
            if req.gateway is None:
                warnings.append(
                    f"{req.interface} will no longer have a default gateway ({before['gateway']} today)."
                )
            elif before["gateway"] is None:
                warnings.append(f"{req.interface} gets a default gateway: {req.gateway}.")
            else:
                warnings.append(f"The default gateway changes from {before['gateway']} to {req.gateway}.")
        if before["method"] == "dhcp" and req.method == "static":
            warnings.append(f"{req.interface} stops using DHCP.")
        if req.ipv6 is not None:
            gw6 = req.ipv6.gateway if req.ipv6.method == "static" else None
            if req.ipv6.method == "static" and gw6 != b6["gateway"]:
                if gw6 is None and b6["gateway"]:
                    warnings.append(
                        f"{req.interface} will no longer have an IPv6 default gateway ({b6['gateway']} today)."
                    )
                elif gw6 is not None:
                    warnings.append(
                        f"The IPv6 default gateway changes from {b6['gateway']} to {gw6}."
                        if b6["gateway"]
                        else f"{req.interface} gets an IPv6 default gateway: {gw6}."
                    )
            if req.ipv6.method != "auto" and b6["dynamic_addresses"]:
                warnings.append(
                    f"{req.interface} stops taking IPv6 addresses from router advertisements and DHCPv6."
                )
        if req.routes is not None:
            wanted = {(r.to, r.via) for r in req.routes}
            gone = [r for r in before.get("routes") or [] if (r["to"], r["via"]) not in wanted]
            if gone:
                warnings.append(
                    "Traffic for "
                    + ", ".join(r["to"] for r in gone)
                    + " no longer takes its static route and follows the default route instead."
                )
        return warnings

    # ---- reading another tool's setup ---------------------------------------------------------------

    async def inspect(self, s: Server, kind: str) -> dict[str, Any]:
        """What another tool set up on the server, as the helper reads it (it needs root for that)."""
        target = await self.servers.target_for(s)
        try:
            async with transport.connect(target, self.settings.ssh_connect_timeout_seconds) as conn:
                return await helper.call(conn, Cmd.HELPER_INSPECT, {"kind": kind})
        except helper.HelperRefused as e:
            if e.code == "usage":
                raise ValidationFailed(
                    f"The change helper on {s.name} is too old to read another tool's setup. Install the current one."
                ) from e
            raise ValidationFailed(f"{s.name} could not be read: {e.message}", code=e.code) from e
        except helper.HelperUnavailable as e:
            raise ValidationFailed(f"The change helper on {s.name} is not ready: {e.message}") from e
        except transport.SSHError as e:
            raise Conflict(f"Lanvex could not reach {s.name}: {e.message}") from e

    # ---- confirmation in the browser ---------------------------------------------------------------

    async def browser_address(self, c: ServerChange, host: str) -> BrowserAddress:
        """Whether `host` (how this browser reaches Lanvex) is one of the changed server's own addresses:
        only then does reaching Lanvex show that the server's network still works."""
        _, facts = await self.servers.latest_facts(c.server_id)
        own = {
            str(ipaddress.ip_interface(a.address).ip): i
            for i in (facts.interfaces if facts else [])
            for a in i.addresses
            if not ipaddress.ip_interface(a.address).ip.is_loopback
        }
        name = host.strip("[]")
        try:
            addresses = [str(ipaddress.ip_address(name))]
        except ValueError:
            try:
                addresses = await transport.resolve(name)
            except transport.SSHError:
                addresses = []
        iface = next((own[a] for a in addresses if a in own), None)
        if iface is None:
            return BrowserAddress(host=name, on_server=False)
        vpn = is_vpn(iface)
        return BrowserAddress(host=name, on_server=not vpn, interface=iface.name, vpn=vpn)

    async def decide(
        self,
        c: ServerChange,
        user: User,
        decision: Literal["keep", "undo"],
        where: BrowserAddress,
        acknowledge_indirect: bool,
    ) -> ServerChange:
        await self.db.refresh(c, with_for_update=True)  # one decision, even with two browsers
        b = c.browser or {}
        if not awaiting_browser(c):
            if b.get("decision"):
                raise Conflict(
                    f"Change #{c.number} was already {'kept' if b['decision'] == 'keep' else 'undone'} by {b.get('by')}."
                )
            raise Conflict(f"Change #{c.number} is not waiting for a decision in the browser.")
        if c.deadline_at and utcnow() > c.deadline_at - CONFIRM_MARGIN:
            raise Conflict(
                "Too late: the server is restoring its previous configuration by itself.", code="too_late"
            )
        if decision == "keep" and not where.on_server and not acknowledge_indirect:
            raise Conflict(
                f"This browser reaches Lanvex at {where.host}, which is not one of {c.server_name}'s own addresses, "
                f"so reaching Lanvex from here does not show that {c.server_name}'s network still works. Keep it "
                "anyway only if you checked that yourself.",
                code="indirect_browser",
            )
        c.browser = {
            **b,
            "decision": decision,
            "by": user.username,
            "at": utcnow().isoformat(),
            "host": where.host,
            "on_server": where.on_server,
        }
        return c

    # ---- approval --------------------------------------------------------------------------------

    async def approve(self, c: ServerChange, user: User, confirm_name: str) -> ServerChange:
        if c.status != ChangeStatus.PENDING_APPROVAL:
            raise Conflict(
                f"Change #{c.number} is {c.status.value.replace('_', ' ')}, not waiting for approval."
            )
        blocker = approve_blocker(c, user, self.settings)
        if blocker:
            raise PermissionDenied(blocker)
        s = await self.servers.get(c.server_id)
        if not s.changes_enabled:
            raise Conflict("Changes are no longer enabled for this server.")
        if confirm_name != s.name:
            raise ValidationFailed(
                "Type the server's name exactly to approve.", fields={"confirm_name": [f"Type {s.name}."]}
            )
        c.status = ChangeStatus.APPROVED
        c.approved_by_id, c.approved_by_name, c.approved_at = user.id, user.username, utcnow()
        note(c, f"Approved by {user.username}.")
        return c

    async def cancel(self, c: ServerChange, user: User) -> ServerChange:
        if c.status not in (ChangeStatus.PENDING_APPROVAL, ChangeStatus.APPROVED):
            raise Conflict(
                f"Change #{c.number} is {c.status.value.replace('_', ' ')} and can no longer be cancelled."
            )
        c.status = ChangeStatus.CANCELLED
        c.cancelled_by_name, c.finished_at = user.username, utcnow()
        c.outcome = f"Cancelled by {user.username}. Nothing was changed on the server."
        note(c, c.outcome)
        return c
