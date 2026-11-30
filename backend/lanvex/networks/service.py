"""A server's networks: what Lanvex Core documents, what the server has, and the change in between.

A network on a server is documented in Lanvex Core as a virtual interface of the server's device with a
parent interface and one VLAN (802.1Q mode access, or a single tagged VLAN), and the server's IPv4 address
on it. Its DHCP pool is an IP range in that network tagged lanvex-dhcp (lease time in the custom field
dhcp_lease_time); a fixed address is an IP address in the network with the custom field mac_address.

Lanvex compares that with the server's last read and prepares the change that makes the server match.
Lanvex Core is never written here except when an administrator adds or removes a network or a fixed
address, and the server is never changed except through that approved change.
"""

import fnmatch
import ipaddress
import re
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from lanvex.changes.schemas import (
    AccessRule,
    AccessSettings,
    AccessSpec,
    Destination,
    DhcpPool,
    DhcpSpec,
    DnsFilter,
    NetworksRequest,
    Reservation,
    VlanSpec,
)
from lanvex.changes.service import NETWORK_STACKS, check_ssh_kept
from lanvex.core.errors import Conflict, LanvexError, NotFound, ValidationFailed
from lanvex.integrations.linux.facts import HostFacts
from lanvex.ipam.prefixes import GATEWAY_TAG_SLUG
from lanvex.netbox.client import NetBoxClient
from lanvex.networks.models import DnsBlockList
from lanvex.networks.schemas import (
    FixedAddress,
    FixedIn,
    ImportedNetwork,
    Lease,
    NetworksView,
    NewNetwork,
    OnServer,
    Pool,
    ServerNetwork,
    SwitchCarry,
    check_pool,
)
from lanvex.servers.models import Server
from lanvex.servers.service import ServerService

DHCP_TAG_SLUG = "lanvex-dhcp"
MAC_FIELD = "mac_address"
LEASE_FIELD = "dhcp_lease_time"
ACCESS_FIELD = "lanvex_access"
DEFAULT_LEASE = "12h"
MAX_BLOCKED = 5000  # domains per DNS filter, its lists' included
DNS_FILTER_NET = ipaddress.ip_network("10.99.53.0/24")  # the helper's DNS_NET
INTERFACES, IPS, RANGES, PREFIXES, VLANS = (
    "dcim/interfaces/",
    "ipam/ip-addresses/",
    "ipam/ip-ranges/",
    "ipam/prefixes/",
    "ipam/vlans/",
)


def _host(address: str) -> str:
    return str(ipaddress.ip_interface(address).ip)


def _macs(iface: dict[str, Any]) -> set[str]:
    """An interface's MAC addresses: NetBox 4.2 and later keep them as objects, earlier ones in a field."""
    found = [m.get("mac_address") for m in iface.get("mac_addresses") or [] if isinstance(m, dict)]
    found += [(iface.get("primary_mac_address") or {}).get("mac_address"), iface.get("mac_address")]
    return {str(m).lower().replace("-", ":") for m in found if m}


def _assigned_to(ip: dict[str, Any]) -> str | None:
    """'BS001 eth0' for an IP address assigned to a device's (or virtual machine's) interface."""
    a = ip.get("assigned_object")
    if not isinstance(a, dict):
        return None
    owner = a.get("device") or a.get("virtual_machine") or {}
    return f"{owner.get('name') or '?'} {a.get('name') or ''}".strip()


def _documented_differs(n: ServerNetwork, v: dict[str, Any]) -> list[str]:
    """Where Lanvex Core documents a network otherwise than Netzverwaltung runs it (Lanvex Core is kept)."""
    out = []
    if v.get("vlan_id") and n.vlan_id is not None and int(v["vlan_id"]) != n.vlan_id:
        out.append(f"VLAN {n.vlan_id} kept as documented (Netzverwaltung: VLAN {v['vlan_id']}).")
    if v.get("parent") and n.parent and v["parent"] != n.parent:
        out.append(f"On {n.parent} as documented (Netzverwaltung: on {v['parent']}).")
    if v.get("address") and n.addresses and v["address"] not in n.addresses:
        out.append(f"Address {', '.join(n.addresses)} kept as documented (Netzverwaltung: {v['address']}).")
    return out


def _vid(iface: dict[str, Any]) -> tuple[int | None, str | None]:
    untagged = iface.get("untagged_vlan")
    tagged = iface.get("tagged_vlans") or []
    vlan = untagged or (tagged[0] if len(tagged) == 1 else None)
    return (vlan.get("vid"), vlan.get("name")) if vlan else (None, None)


def _is_vlan_interface(iface: dict[str, Any]) -> bool:
    kind = (iface.get("type") or {}).get("value")
    return kind == "virtual" and bool(iface.get("parent")) and _vid(iface)[0] is not None


def _access(raw: dict[str, Any]) -> AccessSettings:
    """Access rules as the helper applied them (it validated them)."""
    try:
        return AccessSettings.model_validate({k: v for k, v in raw.items() if k != "interface"})
    except ValidationError:
        return AccessSettings()


def _documented_access(iface: dict[str, Any]) -> tuple[AccessSettings | None, str | None]:
    """The network's access rules from the interface's custom field: (rules, problem)."""
    raw = (iface.get("custom_fields") or {}).get(ACCESS_FIELD)
    if raw in (None, "", {}):
        return AccessSettings(), None
    try:
        return AccessSettings.model_validate(raw), None
    except ValidationError as e:
        first = e.errors()[0]
        return None, f"The access rules documented for {iface['name']} cannot be used: {first['msg']}"


def _in_filter_net(address: str) -> bool:
    try:
        return ipaddress.ip_address(address) in DNS_FILTER_NET
    except ValueError:
        return False


async def load_block_lists(db: AsyncSession) -> dict[str, list[str]]:
    """Lanvex's DNS block lists: name -> domains."""
    rows = (await db.execute(select(DnsBlockList.name, DnsBlockList.domains))).all()
    return {name: list(domains) for name, domains in rows}


def resolve_lists(a: AccessSettings, block_lists: dict[str, list[str]]) -> tuple[AccessSettings, str | None]:
    """The access rules as a server gets them: the named block lists' domains in the DNS filter.
    (rules, problem): with a problem, the rules cannot be used."""
    f = a.dns_filter
    if f is None or not f.lists:
        return a, None
    by_lower = {n.lower(): d for n, d in block_lists.items()}
    unknown = [n for n in f.lists if n.lower() not in by_lower]
    if unknown:
        return a, (
            f"Block list{'s' if len(unknown) > 1 else ''} {', '.join(unknown)} "
            f"{'do' if len(unknown) > 1 else 'does'} not exist."
        )
    block = set(f.block)
    for n in f.lists:
        block.update(by_lower[n.lower()])
    if len(block) > MAX_BLOCKED:
        return a, f"The DNS filter blocks {len(block)} domains with its lists; at most {MAX_BLOCKED}."
    return a.model_copy(update={"dns_filter": DnsFilter(block=sorted(block), allow=f.allow)}), None


TAKEOVER_LABEL = {"netzverwaltung": "Netzverwaltung"}
# Netzverwaltung's firewalld services, as ports (DHCP and DNS are always allowed).
NV_SERVICES = {
    "dhcp": [],
    "dns": [],
    "ssh": ["22/tcp"],
    "samba": ["137-138/udp", "139/tcp", "445/tcp"],
    "http": ["80/tcp"],
    "https": ["443/tcp"],
    "ntp": ["123/udp"],
    "cockpit": ["9090/tcp"],
}


def _policy_rules(xml: str) -> list[dict[str, Any]]:
    """The rich rules of a firewalld policy Netzverwaltung wrote: destination, port, verdict, priority."""
    out = []
    for body in re.findall(r"<rule\b([^>]*)>(.*?)</rule>", xml, re.S):
        attrs, inner = body
        dest = re.search(r'<destination\s+address="([^"]+)"', inner)
        port = re.search(r'<port\s+port="([^"]+)"\s+protocol="([^"]+)"', inner)
        prio = re.search(r'priority="(-?\d+)"', attrs)
        out.append(
            {
                "destination": dest.group(1) if dest else None,
                "port": f"{port.group(1)}/{port.group(2)}" if port else None,
                "accept": "<accept" in inner,
                "priority": int(prio.group(1)) if prio else 0,
            }
        )
    return out


def nv_access(
    v: dict[str, Any],
    vlans: dict[str, dict[str, Any]],
    policies: dict[str, str],
    block_lists: dict[str, list[str]] | None = None,
) -> tuple[AccessSettings, list[str]]:
    """A Netzverwaltung network's access rules in Lanvex's terms, and what did not carry over.
    block_lists: Lanvex's block lists; Netzverwaltung's list names refer to those of the same name."""
    name, a, notes = v["name"], v.get("access") or {}, []
    dests: dict[str, list[str]] = {}
    if a.get("haupt_lan"):
        rule = next(
            (
                r
                for r in _policy_rules(policies.get(f"nv-{name}-egress", ""))
                if r["accept"] and r["priority"] < 0
            ),
            None,
        )
        if rule and rule["destination"]:
            dests[rule["destination"]] = []
        else:
            notes.append(
                f"Main LAN allowed, but its network is not in nv-{name}-egress: add it as a destination."
            )
    if a.get("switch_gui"):
        rules = [
            r
            for r in _policy_rules(policies.get(f"nv-{name}-switch", ""))
            if r["accept"] and r["destination"]
        ]
        for r in rules:
            ports = dests.setdefault(r["destination"], [])
            if r["port"]:
                ports.append(r["port"])
        if not rules:
            notes.append(
                f"Switch interface allowed, but nv-{name}-switch was not found: add it as a destination."
            )
    for peer in a.get("vlans") or []:
        pv = vlans.get(peer)
        if pv and pv.get("address"):
            dests[str(ipaddress.ip_interface(pv["address"]).network)] = []
    services: list[str] = []
    for svc in a.get("services") or []:
        if svc in NV_SERVICES:
            services += NV_SERVICES[svc]
        else:
            notes.append(f"Service {svc} on the server: Lanvex allows ports; add its ports.")
    services += [p if "/" in p else f"{p}/tcp" for p in a.get("ports") or []]
    f = v.get("dns_filter") or {}
    dns_filter = None
    if f.get("enabled"):
        known = {n.lower(): n for n in block_lists or {}}
        names = [str(x) for x in f.get("lists") or []]
        unknown = [x for x in names if x.lower() not in known]
        dns_filter = DnsFilter(
            lists=[known[x.lower()] for x in names if x.lower() in known],
            block=f.get("block") or [],
            allow=f.get("allow") or [],
        )
        if unknown:
            notes.append(
                f"Block list{'s' if len(unknown) > 1 else ''} {', '.join(unknown)} not taken over: Lanvex has no "
                "list of that name."
            )
    access = AccessSettings(
        internet=bool(a.get("internet")),
        destinations=[Destination(network=d, ports=p) for d, p in dests.items()],
        services=services,
        dns_filter=dns_filter,
    )
    return access, notes


def _losses(nv: AccessSettings, mine: AccessSettings) -> list[str]:
    """What devices may reach under Netzverwaltung's rules but not under Lanvex Core's."""
    out = []
    if nv.internet and not mine.internet:
        out.append("the Internet")
    for d in nv.destinations:
        if not any(
            m.network == d.network and (not m.ports or (d.ports and set(d.ports) <= set(m.ports)))
            for m in mine.destinations
        ):
            out.append(d.network + (f" on {', '.join(d.ports)}" if d.ports else ""))
    gone = [p for p in nv.services if p not in mine.services]
    if gone:
        out.append(f"{', '.join(gone)} on the server")
    return out


def takeover_gaps(found: dict[str, Any], req: NetworksRequest) -> tuple[list[str], list[str]]:
    """What Netzverwaltung does on the server that the takeover change would not do: (missing, losses).
    Missing (a network, its DHCP pool, a fixed address, all its access rules) refuses the takeover; a
    partial loss of access is shown in the preview."""
    vlans = {v["name"]: v for v in found.get("vlans") or [] if isinstance(v, dict) and v.get("name")}
    wanted = {v.name for v in req.vlans}
    pools = {p.interface: p for p in (req.dhcp.pools if req.dhcp else [])}
    rules = {
        r.interface: AccessSettings.model_validate(r.model_dump(exclude={"interface"}))
        for r in (req.access.rules if req.access else [])
    }
    missing: list[str] = []
    losses: list[str] = []
    for name, v in sorted(vlans.items()):
        if name not in wanted:
            missing.append(f"{name} is not documented in Lanvex Core.")
            continue
        dhcp = v.get("dhcp") or {}
        pool = pools.get(name)
        if dhcp.get("enabled") and pool is None:
            missing.append(
                f"{name}: Netzverwaltung serves DHCP ({dhcp.get('start')} to {dhcp.get('end')}); Lanvex Core "
                "documents no pool."
            )
        have = {(r.ip, r.mac) for r in pool.reservations} if pool else set()
        for r in v.get("reservations") or [] if dhcp.get("enabled") else []:
            mac = str(r.get("mac") or "").lower().replace("-", ":")
            if (r.get("ip"), mac) not in have:
                label = f" ({r['name']})" if r.get("name") else ""
                missing.append(f"{name}: the fixed address {r.get('ip')} for {mac}{label} is not documented.")
        try:
            nv, _ = nv_access(v, vlans, found.get("policies") or {})
        except (ValidationError, ValueError):
            continue
        mine = rules.get(name) or AccessSettings()
        lost = _losses(nv, mine)
        unfiltered = nv.dns_filter is not None and mine.dns_filter is None
        if mine.is_default and (lost or unfiltered):
            does = ([f"lets its devices reach {'; '.join(lost)}"] if lost else []) + (
                ["filters their DNS"] if unfiltered else []
            )
            missing.append(
                f"{name}: Netzverwaltung {' and '.join(does)}; Lanvex Core documents no access rules."
            )
            continue
        if lost:
            losses.append(
                f"Devices on {name} no longer reach {'; '.join(lost)}: Lanvex Core documents less than "
                "Netzverwaltung allows."
            )
        if unfiltered:
            losses.append(f"DNS on {name} is no longer filtered: Lanvex Core documents no DNS filter for it.")
    return missing, losses


class NetworksService:
    def __init__(self, servers: ServerService, nb: NetBoxClient | None):
        self.servers = servers
        self.nb = nb

    # ---- reading -----------------------------------------------------------------------------------

    def _device(self, s: Server) -> int:
        if self.nb is None:
            raise ValidationFailed("Networks need a connection to Lanvex Core or NetBox.")
        if s.netbox_object_type != "dcim.device" or not s.netbox_object_id:
            raise ValidationFailed(
                f"Link {s.name} to its device in {self.nb.name} first: networks are documented as the device's interfaces."
            )
        return s.netbox_object_id

    async def view(self, s: Server, takeover: str | None = None) -> NetworksView:
        """takeover: another tool whose networks (shown as another tool's) the change replaces."""
        snap, facts = await self.servers.latest_facts(s.id)
        if self.nb is None or s.netbox_object_type != "dcim.device" or not s.netbox_object_id:
            return NetworksView(
                linked=False,
                supported=facts.stack.key in NETWORK_STACKS if facts else None,
                stack_label=facts.stack.primary if facts else None,
                read_at=facts.collected_at if facts else None,
                networks=[],
                in_sync=True,
                change=None,
                missing_fields=[],
                other_leases=[],
            )
        device = s.netbox_object_id
        interfaces = await self.nb.list_all(INTERFACES, {"device_id": device}, cap=5000)
        device_ips = await self.nb.list_all(IPS, {"device_id": device}, cap=5000)
        by_iface: dict[int, list[str]] = {}
        for ip in device_ips:
            obj = ip.get("assigned_object") or {}
            if ip.get("family", {}).get("value", 4) == 4 and ":" not in ip["address"] and obj.get("id"):
                by_iface.setdefault(obj["id"], []).append(ip["address"])
        documented = [i for i in interfaces if _is_vlan_interface(i)]
        nets = sorted(
            {
                str(ipaddress.ip_interface(a).network)
                for i in documented
                for a in by_iface.get(i["id"], [])[:1]
            }
        )
        ranges = await self._ranges(nets)
        fixed = await self._fixed(nets, {_host(a) for addrs in by_iface.values() for a in addrs})
        missing_fields = []
        sample = next((ip for ip in device_ips), None)
        if sample is not None and MAC_FIELD not in (sample.get("custom_fields") or {}):
            missing_fields.append(f"{MAC_FIELD} (on IP addresses)")
        if ranges and LEASE_FIELD not in (ranges[0].get("custom_fields") or {}):
            missing_fields.append(f"{LEASE_FIELD} (on IP ranges)")
        if documented and ACCESS_FIELD not in (documented[0].get("custom_fields") or {}):
            missing_fields.append(f"{ACCESS_FIELD} (on interfaces)")
        applied = {r["interface"]: _access(r) for r in (facts.lanvex_access if facts is not None else [])}
        block_lists = await load_block_lists(self.servers.db)

        ours = {}
        present = {}
        if facts is not None:
            present = {i.name: i for i in facts.interfaces}
            ours = {i.name: i for i in facts.interfaces if facts.lanvex_owned(i)}
        served = {p.interface: p for p in (facts.dhcp.pools if facts and facts.dhcp else [])}
        leases = facts.dhcp.leases if facts and facts.dhcp else []
        fixed_macs = {(f.ip, f.mac) for f in fixed}

        networks: list[ServerNetwork] = []
        vlans: list[VlanSpec] = []
        pools: list[DhcpPool] = []
        rules: list[AccessRule] = []
        claimed: set[str] = set()

        def keep_as_is(name: str) -> None:
            """A Lanvex VLAN that this change must leave exactly as the server has it (protected, or
            documented incompletely): the change lists the whole set, so leaving it out would remove it."""
            p = ours.get(name)
            if p is None:
                return
            current = sorted(a.address for a in p.addresses if a.family == 4 and not a.dynamic)
            if not current or p.parent is None or p.vlan_id is None:
                return
            vlans.append(VlanSpec(name=name, parent=p.parent, id=p.vlan_id, addresses=current))
            keep = applied.get(name)
            if keep is not None and not keep.is_default:
                rules.append(AccessRule(interface=name, **keep.model_dump()))
            if name in served:
                sp = served[name]
                pools.append(
                    DhcpPool(
                        interface=name,
                        start=sp.start,
                        end=sp.end,
                        lease=sp.lease or DEFAULT_LEASE,
                        router=sp.router,
                        dns=list(sp.dns) or None,
                        reservations=[
                            Reservation(mac=r.mac, ip=r.ip, name=r.name or "") for r in sp.reservations
                        ],
                    )
                )

        for i in sorted(documented, key=lambda x: x["name"]):
            name = i["name"]
            vid, vlan_name = _vid(i)
            addresses = sorted(a for a in by_iface.get(i["id"], []) if ":" not in a)
            network = str(ipaddress.ip_interface(addresses[0]).network) if addresses else None
            net = ipaddress.ip_network(network) if network else None
            pool = self._pool_in(ranges, net)
            mine = [f for f in fixed if net and ipaddress.ip_address(f.ip) in net]
            on_server = None
            if name in present:
                p = present[name]
                on_server = OnServer(
                    parent=p.parent,
                    id=p.vlan_id,
                    addresses=sorted(a.address for a in p.addresses if a.family == 4 and not a.dynamic),
                )
            status, note = self._status(s, name, i, vid, addresses, facts, ours, on_server)
            spec_pool = None
            access, problem = _documented_access(i)
            resolved = None
            if access is not None:
                resolved, problem = resolve_lists(access, block_lists)
                if problem:
                    resolved = None
            filtered = False
            if status in ("protected", "incomplete"):
                keep_as_is(name)
            if status == "foreign" and takeover:
                status, note = (
                    "missing",
                    f"Lanvex takes {name} over from {TAKEOVER_LABEL[takeover]} in this change.",
                )
            if status in ("in_sync", "missing", "differs"):
                vlans.append(VlanSpec(name=name, parent=i["parent"]["name"], id=vid, addresses=addresses))  # type: ignore[arg-type]
                # Unusable documentation: the rules stay as the server has them until it is fixed.
                wanted = resolved if resolved is not None else applied.get(name)
                if wanted is not None and wanted.dns_filter is not None and pool is None:
                    problem = (
                        problem
                        or f"The DNS filter on {name} needs a DHCP pool; it stays off until there is one."
                    )
                    wanted = wanted.model_copy(update={"dns_filter": None})
                if wanted is not None and not wanted.is_default:
                    rules.append(AccessRule(interface=name, **wanted.model_dump()))
                filtered = wanted is not None and wanted.dns_filter is not None
                if pool is not None:
                    own = _host(addresses[0])
                    spec_pool = DhcpPool(
                        interface=name,
                        start=pool.start,
                        end=pool.end,
                        lease=pool.lease,
                        router=own,
                        dns=[own],
                        reservations=[Reservation(mac=f.mac, ip=f.ip, name=f.name or "") for f in mine],
                    )
                    pools.append(spec_pool)
            here = [lz for lz in leases if net and ipaddress.ip_address(lz.ip) in net]
            claimed |= {lz.ip for lz in here}
            networks.append(
                ServerNetwork(
                    name=name,
                    parent=(i.get("parent") or {}).get("name"),
                    vlan_id=vid,
                    vlan_name=vlan_name,
                    addresses=addresses,
                    network=network,
                    netbox_interface_id=i["id"],
                    status=status,
                    note=note,
                    on_server=on_server,
                    pool=pool,
                    fixed=mine,
                    dhcp=(
                        self._dhcp_status(spec_pool, served.get(name), facts, filtered)
                        if status in ("in_sync", "missing", "differs")
                        else None
                    ),
                    leases=[self._lease(lz, fixed_macs) for lz in here],
                    access=access,
                    access_on_server=(applied.get(name) or AccessSettings()) if name in ours else None,
                    access_status=(
                        "invalid"
                        if problem
                        else (
                            ("in_sync" if (applied.get(name) or AccessSettings()) == resolved else "differs")
                            if status in ("in_sync", "differs")
                            else None
                        )
                    ),
                    access_problem=problem,
                )
            )
        documented_names = {i["name"] for i in documented}
        for name, p in sorted(ours.items()):
            if name in documented_names:
                continue
            guard = next((g for g in s.protected_interfaces or [] if fnmatch.fnmatchcase(name, g)), None)
            if guard is not None:
                keep_as_is(name)
            networks.append(
                ServerNetwork(
                    name=name,
                    parent=p.parent,
                    vlan_id=p.vlan_id,
                    addresses=[],
                    network=None,
                    netbox_interface_id=None,
                    status="protected" if guard else "removed",
                    note=(
                        f"Protected on {s.name} ({guard}). Lanvex leaves it alone."
                        if guard
                        else f"Lanvex created {name} on the server, and Lanvex Core no longer documents it."
                    ),
                    on_server=OnServer(
                        parent=p.parent,
                        id=p.vlan_id,
                        addresses=sorted(a.address for a in p.addresses if a.family == 4 and not a.dynamic),
                    ),
                    pool=None,
                    fixed=[],
                    dhcp=None
                    if guard
                    else ("removed" if name in served else ("none" if facts and facts.dhcp else None)),
                    leases=[],
                )
            )
        supported = facts.stack.key in NETWORK_STACKS if facts else None
        in_sync = (
            all(n.status not in ("missing", "differs", "removed") for n in networks)
            and all(n.dhcp in (None, "in_sync", "none") for n in networks)
            and all(n.access_status in (None, "in_sync", "invalid") for n in networks)
        )
        # Lanvex's dnsmasq file serving an interface no longer in the plan also needs a change.
        if (
            facts
            and facts.dhcp
            and set(served)
            - {p.interface for p in pools}
            - {n.name for n in networks if n.status == "removed"}
        ):
            in_sync = False
        change = None
        if facts is not None and supported and not in_sync:
            change = NetworksRequest(
                kind="networks",
                vlans=vlans,
                dhcp=DhcpSpec(pools=pools),
                access=AccessSpec(rules=rules),
                takeover=takeover,  # type: ignore[arg-type]
            )
        if facts is not None:
            await self._switch_ports(networks, present)
        return NetworksView(
            linked=True,
            supported=supported,
            stack_label=facts.stack.primary if facts else None,
            read_at=facts.collected_at if facts else None,
            networks=networks,
            in_sync=in_sync,
            change=change,
            missing_fields=missing_fields,
            other_leases=[self._lease(lz, fixed_macs) for lz in leases if lz.ip not in claimed],
        )

    async def _switch_ports(self, networks: list[ServerNetwork], present: dict[str, Any]) -> None:
        """For each network, the switch port its trunk is plugged into (where a switch Lanvex reads
        learned the trunk's MAC address), and whether that port carries the VLAN."""
        from lanvex.switches.ports import port_map

        wanted = [n for n in networks if n.vlan_id and n.parent and n.status not in ("removed", "protected")]
        if not wanted:
            return
        pm = await port_map(self.servers.db)
        for n in wanted:
            trunk = present.get(n.parent or "")
            m = pm.placed.get((trunk.mac or "").lower()) if trunk is not None else None
            if m is None or m.switch_id not in pm.facts:
                continue
            f = pm.facts[m.switch_id]
            port = f.port(m.if_index)
            if port is None:
                continue
            vid = n.vlan_id or 0
            n.switch = SwitchCarry(
                switch_id=m.switch_id,
                switch_name=pm.switches[m.switch_id].name,
                if_index=port.index,
                port=port.name,
                carried=vid in port.untagged or vid in port.tagged,
                vlan_exists=any(v.id == vid for v in f.vlans),
                untagged=port.untagged[0] if port.untagged else port.pvid,
                tagged=sorted(port.tagged),
                changes_enabled=pm.switches[m.switch_id].changes_enabled,
            )

    def _status(
        self,
        s: Server,
        name: str,
        iface: dict[str, Any],
        vid: int | None,
        addresses: list[str],
        facts: HostFacts | None,
        ours: dict[str, Any],
        on_server: OnServer | None,
    ) -> tuple[str, str | None]:
        if not addresses:
            return "incomplete", f"Lanvex Core documents no IPv4 address on {name}."
        guard = next((p for p in s.protected_interfaces or [] if fnmatch.fnmatchcase(name, p)), None)
        if guard is not None:
            return (
                "protected",
                f"Protected on {s.name} ({guard}): another tool manages it. Lanvex leaves it alone.",
            )
        if facts is None:
            return "unknown", None
        if on_server is not None and name not in ours:
            return (
                "foreign",
                f"{name} exists on {s.name} and was not created by Lanvex. Lanvex leaves it alone.",
            )
        if on_server is None:
            return "missing", None
        want = ((iface.get("parent") or {}).get("name"), vid, sorted(addresses))
        have = (on_server.parent, on_server.id, sorted(on_server.addresses))
        return ("in_sync", None) if want == have else ("differs", None)

    def _dhcp_status(
        self, want: DhcpPool | None, have: Any, facts: HostFacts | None, filtered: bool = False
    ) -> str | None:
        """filtered: devices get the network's DNS filter as their DNS server (an address in
        10.99.53.0/24, which the helper picks) instead of the pool's."""
        if facts is None or facts.dhcp is None:
            return None
        if want is None:
            return "removed" if have is not None else "none"
        if have is None:
            return "missing"
        if filtered:
            dns_ok = len(have.dns) == 1 and _in_filter_net(have.dns[0])
        else:
            dns_ok = list(have.dns) == want.dns
        settings_ok = (have.start, have.end, have.lease, have.router) == (
            want.start,
            want.end,
            want.lease,
            want.router,
        )
        fixed_ok = {(r.mac, r.ip, r.name or "") for r in have.reservations} == {
            (r.mac, r.ip, r.name) for r in want.reservations
        }
        same = dns_ok and settings_ok and fixed_ok
        return "in_sync" if same else "differs"

    @staticmethod
    def _lease(lz: Any, fixed: set[tuple[str, str]]) -> Lease:
        return Lease(
            ip=lz.ip,
            mac=lz.mac,
            hostname=lz.hostname,
            expires_at=lz.expires_at,
            fixed=(lz.ip, lz.mac) in fixed,
        )

    async def _ranges(self, nets: list[str]) -> list[dict[str, Any]]:
        if not nets:
            return []
        assert self.nb is not None
        try:
            return await self.nb.list_all(RANGES, {"parent": nets, "tag": DHCP_TAG_SLUG}, cap=1000)
        except ValidationFailed:  # the tag does not exist yet: no pools
            return []

    @staticmethod
    def _pool_in(ranges: list[dict[str, Any]], net: Any) -> Pool | None:
        if net is None:
            return None
        for r in sorted(ranges, key=lambda x: x["id"]):
            start, end = _host(r["start_address"]), _host(r["end_address"])
            if ipaddress.ip_address(start) in net and ipaddress.ip_address(end) in net:
                lease = (r.get("custom_fields") or {}).get(LEASE_FIELD) or DEFAULT_LEASE
                return Pool(start=start, end=end, lease=lease, ip_range_id=r["id"])
        return None

    async def _fixed(self, nets: list[str], own: set[str]) -> list[FixedAddress]:
        if not nets:
            return []
        assert self.nb is not None
        out = []
        for ip in await self.nb.list_all(IPS, {"parent": nets}, cap=5000):
            mac = ((ip.get("custom_fields") or {}).get(MAC_FIELD) or "").lower()
            host = _host(ip["address"])
            if mac and host not in own:
                out.append(
                    FixedAddress(
                        ip=host,
                        mac=mac,
                        name=ip.get("dns_name") or None,
                        ip_id=ip["id"],
                        device=_assigned_to(ip),
                    )
                )
        return sorted(out, key=lambda f: ipaddress.ip_address(f.ip))

    # ---- documenting --------------------------------------------------------------------------------

    async def add(self, s: Server, body: NewNetwork) -> list[str]:
        """Document a new network on the server in Lanvex Core. Returns what was created, in order."""
        device_id = self._device(s)
        assert self.nb is not None
        device = await self.nb.get(f"dcim/devices/{device_id}/")
        site_id = (device.get("site") or {}).get("id")
        interfaces = {
            i["name"]: i for i in await self.nb.list_all(INTERFACES, {"device_id": device_id}, cap=5000)
        }
        if body.name in interfaces:
            raise ValidationFailed(
                f"{device['name']} already has an interface {body.name} in {self.nb.name}.",
                fields={"name": ["Taken."]},
            )
        parent = interfaces.get(body.parent)
        if parent is None:
            raise ValidationFailed(
                f"{self.nb.name} does not document {body.parent} on {device['name']}. Record the server's interfaces first "
                "(Documented vs. on the server).",
                fields={"parent": ["Not documented."]},
            )
        guard = next((p for p in s.protected_interfaces or [] if fnmatch.fnmatchcase(body.name, p)), None)
        if guard is not None:
            raise ValidationFailed(
                f"{body.name} is protected on {s.name} ({guard}). Choose another name.",
                fields={"name": ["Protected."]},
            )
        iface = ipaddress.ip_interface(body.address)
        clash = await self.nb.list_all(IPS, {"address": str(iface.ip)}, cap=10)
        if clash:
            raise ValidationFailed(
                f"{iface.ip} is already documented in {self.nb.name}.",
                fields={"address": ["Already documented."]},
            )
        created: list[str] = []
        try:
            vlan = await self._vlan(body, site_id, created)
            await self._prefix(str(iface.network), vlan["id"], site_id, created)
            new_iface = await self.nb.post(
                INTERFACES,
                {
                    "device": device_id,
                    "name": body.name,
                    "type": "virtual",
                    "parent": parent["id"],
                    "mode": "access",
                    "untagged_vlan": vlan["id"],
                    "description": "Network added in Lanvex",
                },
            )
            created.append(f"interface {body.name}")
            gateway_tag = await self._tag(
                GATEWAY_TAG_SLUG,
                "Lanvex gateway",
                "Marks the gateway address of a prefix (managed by Lanvex).",
            )
            await self.nb.post(
                IPS,
                {
                    "address": body.address,
                    "assigned_object_type": "dcim.interface",
                    "assigned_object_id": new_iface["id"],
                    "status": "active",
                    "tags": [gateway_tag],
                    "description": f"{s.name} on {body.name}",
                },
            )
            created.append(f"address {body.address}")
            if body.pool_start and body.pool_end:
                await self._create_pool(body.address, body.pool_start, body.pool_end, body.lease, created)
        except LanvexError as e:
            if not created:
                raise
            raise Conflict(
                f"{self.nb.name} refused part of the new network: {e.message} Already created: {', '.join(created)}."
            ) from e
        return created

    async def _vlan(self, body: NewNetwork, site_id: int | None, created: list[str]) -> dict[str, Any]:
        assert self.nb is not None
        found = await self.nb.list_all(
            VLANS, {"vid": body.vlan_id, "site_id": site_id} if site_id else {"vid": body.vlan_id}, cap=10
        )
        if not found and site_id:
            found = await self.nb.list_all(
                VLANS, {"vid": body.vlan_id, "site_id": "null", "group_id": "null"}, cap=10
            )
        if found:
            return found[0]
        vlan = await self.nb.post(
            VLANS,
            {
                "vid": body.vlan_id,
                "name": body.vlan_name or body.name,
                "status": "active",
                **({"site": site_id} if site_id else {}),
            },
        )
        created.append(f"VLAN {body.vlan_id}")
        return vlan

    async def _prefix(self, network: str, vlan_id: int, site_id: int | None, created: list[str]) -> None:
        assert self.nb is not None
        found = await self.nb.list_all(PREFIXES, {"prefix": network, "vrf_id": "null"}, cap=10)
        if found:
            if not found[0].get("vlan"):
                await self.nb.patch(f"{PREFIXES}{found[0]['id']}/", {"vlan": vlan_id})
            return
        await self.nb.post(
            PREFIXES,
            {
                "prefix": network,
                "status": "active",
                "vlan": vlan_id,
                **({"scope_type": "dcim.site", "scope_id": site_id} if site_id else {}),
            },
        )
        created.append(f"prefix {network}")

    async def _tag(self, slug: str, name: str, description: str) -> int:
        assert self.nb is not None
        page = await self.nb.page("extras/tags/", {"slug": slug}, limit=1)
        if page.results:
            return int(page.results[0]["id"])
        raw = await self.nb.post(
            "extras/tags/", {"name": name, "slug": slug, "color": "16a34a", "description": description}
        )
        return int(raw["id"])

    async def _create_pool(self, address: str, start: str, end: str, lease: str, created: list[str]) -> None:
        """The pool as a new IP range tagged lanvex-dhcp, or an IP range Lanvex Core already has with
        exactly these bounds, tagged. A range overlapping it with other bounds is refused by name."""
        assert self.nb is not None
        start, end = check_pool(address, start, end)
        net = ipaddress.ip_interface(address).network
        plen = net.prefixlen
        tag = await self._tag(DHCP_TAG_SLUG, "Lanvex DHCP", "An IP range Lanvex serves by DHCP.")
        lo, hi = ipaddress.ip_address(start), ipaddress.ip_address(end)
        for r in await self.nb.list_all(RANGES, {"parent": str(net)}, cap=1000):
            r_lo, r_hi = (
                ipaddress.ip_address(_host(r["start_address"])),
                ipaddress.ip_address(_host(r["end_address"])),
            )
            if (r_lo, r_hi) == (lo, hi):
                tags = [t["id"] for t in r.get("tags") or []]
                await self.nb.patch(
                    f"{RANGES}{r['id']}/",
                    {
                        "tags": tags if tag in tags else [*tags, tag],
                        "custom_fields": {LEASE_FIELD: None if lease == DEFAULT_LEASE else lease},
                    },
                )
                created.append(
                    f"DHCP pool {start} to {end} (the IP range Lanvex Core had, tagged {DHCP_TAG_SLUG})"
                )
                return
            if r_lo <= hi and lo <= r_hi:
                raise ValidationFailed(
                    f"Lanvex Core has the IP range {r_lo} to {r_hi} in {net}, which overlaps the pool {start} to {end}. "
                    f"Give the pool exactly that range's bounds to use it, or change the range in Lanvex Core.",
                    fields={"start": [f"Overlaps {r_lo} to {r_hi}."]},
                )
        body: dict[str, Any] = {
            "start_address": f"{start}/{plen}",
            "end_address": f"{end}/{plen}",
            "status": "active",
            "tags": [tag],
            "description": "DHCP pool (Lanvex)",
        }
        if lease != DEFAULT_LEASE:
            body["custom_fields"] = {LEASE_FIELD: lease}
        await self.nb.post(RANGES, body)
        created.append(f"DHCP pool {start} to {end}")

    async def _network(self, s: Server, name: str) -> ServerNetwork:
        view = await self.view(s)
        n = next((x for x in view.networks if x.name == name and x.netbox_interface_id), None)
        if n is None:
            raise NotFound(f"Lanvex Core documents no network {name} on {s.name}.")
        return n

    async def set_access(self, s: Server, name: str, body: AccessSettings) -> None:
        """What devices on the network may reach, in the interface's custom field (null: the default)."""
        self._device(s)
        assert self.nb is not None
        view = await self.view(s)
        if any(f.startswith(ACCESS_FIELD) for f in view.missing_fields):
            raise ValidationFailed(
                f"{self.nb.name} has no custom field {ACCESS_FIELD} on interfaces yet. Lanvex Core 0.9 creates it; "
                "with your own NetBox, see docs/networks.md."
            )
        n = await self._network(s, name)
        if not n.network:
            raise ValidationFailed(f"Document an IPv4 address on {name} first.")
        if body.dns_filter is not None and n.pool is None:
            raise ValidationFailed(
                f"A DNS filter on {name} needs a DHCP pool there: devices learn the filter as their DNS server from it.",
                fields={"dns_filter": ["Needs a DHCP pool."]},
            )
        block_lists = await load_block_lists(self.servers.db)
        _, problem = resolve_lists(body, block_lists)
        if problem:
            raise ValidationFailed(problem, fields={"dns_filter": [problem]})
        if body.dns_filter is not None and body.dns_filter.lists:  # the lists' own spelling
            by_lower = {n.lower(): n for n in block_lists}
            f = body.dns_filter.model_copy(
                update={"lists": [by_lower[n.lower()] for n in body.dns_filter.lists]}
            )
            body = body.model_copy(update={"dns_filter": f})
        own = ipaddress.ip_network(n.network)
        for d in body.destinations:
            if ipaddress.ip_network(d.network).overlaps(own):
                raise ValidationFailed(
                    f"{d.network} is {name}'s own network.",
                    fields={"destinations": [f"{d.network} is this network."]},
                )
        await check_ssh_kept(s, {name: body}, {name: n.addresses})
        await self.nb.patch(
            f"{INTERFACES}{n.netbox_interface_id}/",
            {
                "custom_fields": {
                    ACCESS_FIELD: None if body.is_default else body.model_dump(mode="json", exclude_none=True)
                }
            },
        )

    async def import_netzverwaltung(self, s: Server, found: dict[str, Any]) -> list[ImportedNetwork]:
        """Document Netzverwaltung's networks in Lanvex Core: VLAN, address, pool, fixed addresses and access
        rules. For a network already documented, what Lanvex Core lacks is added and what it has is kept, each
        named in the report. The server does not change."""
        self._device(s)
        vlans = {v["name"]: v for v in found.get("vlans") or [] if isinstance(v, dict) and v.get("name")}
        documented = {n.name: n for n in (await self.view(s)).networks if n.netbox_interface_id}
        block_lists = await load_block_lists(self.servers.db)
        report: list[ImportedNetwork] = []
        for name, v in vlans.items():
            dhcp = v.get("dhcp") or {}
            pool = (dhcp.get("start"), dhcp.get("end")) if dhcp.get("enabled") else None
            lease = dhcp.get("lease") or DEFAULT_LEASE
            notes: list[str] = []
            n = documented.get(name)
            if n is None:
                try:
                    await self.add(
                        s,
                        NewNetwork(
                            name=name,
                            parent=v.get("parent") or "",
                            vlan_id=int(v.get("vlan_id") or 0),
                            vlan_name=(v.get("description") or name)[:64],
                            address=v.get("address") or "",
                            pool_start=pool[0] if pool else None,
                            pool_end=pool[1] if pool else None,
                            lease=lease,
                        ),
                    )
                except (LanvexError, ValidationError, ValueError) as e:
                    report.append(
                        ImportedNetwork(name=name, result="failed", notes=[getattr(e, "message", str(e))])
                    )
                    continue
                result = "documented"
                fixed: dict[str, str] = {}
                access_documented = False
            else:
                result = "already documented"
                notes += _documented_differs(n, v)
                if pool and n.pool is None:
                    try:
                        await self.set_pool(s, name, pool[0], pool[1], lease)
                        notes.append(f"DHCP pool {pool[0]} to {pool[1]} added.")
                        result = "completed"
                    except (LanvexError, ValidationError, ValueError) as e:
                        notes.append(f"DHCP pool: {getattr(e, 'message', str(e))}")
                elif pool and n.pool and (n.pool.start, n.pool.end) != pool:
                    notes.append(
                        f"DHCP pool kept as documented: {n.pool.start} to {n.pool.end} "
                        f"(Netzverwaltung: {pool[0]} to {pool[1]})."
                    )
                fixed = {f.ip: f.mac for f in n.fixed}
                access_documented = n.access is not None and not n.access.is_default
            for r in v.get("reservations") or []:
                ip, mac = r.get("ip"), str(r.get("mac") or "").lower()
                if fixed.get(ip) == mac:
                    continue
                if ip in fixed:
                    notes.append(
                        f"Fixed address {ip} kept as documented: {fixed[ip]} (Netzverwaltung: {mac})."
                    )
                    continue
                try:
                    await self.set_fixed(
                        s, name, FixedIn(ip=r["ip"], mac=r["mac"], name=r.get("name") or None)
                    )
                    if n is not None:
                        notes.append(f"Fixed address {ip} for {mac} added.")
                        result = "completed"
                except (LanvexError, ValidationError, ValueError, KeyError) as e:
                    notes.append(f"Fixed address {ip}: {getattr(e, 'message', str(e))}")
            try:
                access, more = nv_access(v, vlans, found.get("policies") or {}, block_lists)
                notes += more
                if access.is_default:
                    pass
                elif access_documented:
                    assert n is not None and n.access is not None
                    if n.access != access:
                        notes.append("Access rules kept as documented; they differ from Netzverwaltung's.")
                else:
                    await self.set_access(s, name, access)
                    if n is not None:
                        notes.append("Access rules added.")
                        result = "completed"
            except (LanvexError, ValidationError, ValueError) as e:
                notes.append(f"Access rules: {getattr(e, 'message', str(e))}")
            report.append(ImportedNetwork(name=name, result=result, notes=notes))
        return report

    async def set_pool(self, s: Server, name: str, start: str | None, end: str | None, lease: str) -> None:
        """Create, change or remove a network's DHCP pool (None for both removes it)."""
        self._device(s)
        assert self.nb is not None
        n = await self._network(s, name)
        if not n.addresses:
            raise ValidationFailed(f"Document an IPv4 address on {name} first.")
        if start is None or end is None:
            if n.pool and n.pool.ip_range_id:
                await self.nb.delete(f"{RANGES}{n.pool.ip_range_id}/")
            return
        try:
            start, end = check_pool(n.addresses[0], start, end)
        except ValueError as e:
            raise ValidationFailed(str(e), fields={"start": [str(e)]}) from e
        if n.pool and n.pool.ip_range_id:
            plen = ipaddress.ip_interface(n.addresses[0]).network.prefixlen
            await self.nb.patch(
                f"{RANGES}{n.pool.ip_range_id}/",
                {
                    "start_address": f"{start}/{plen}",
                    "end_address": f"{end}/{plen}",
                    "custom_fields": {LEASE_FIELD: None if lease == DEFAULT_LEASE else lease},
                },
            )
        else:
            await self._create_pool(n.addresses[0], start, end, lease, [])

    async def set_fixed(self, s: Server, name: str, body: FixedIn) -> None:
        """A fixed address for one device: an IP address in the network with its MAC address."""
        self._device(s)
        assert self.nb is not None
        n = await self._network(s, name)
        if not n.network:
            raise ValidationFailed(f"Document an IPv4 address on {name} first.")
        net = ipaddress.ip_network(n.network)
        ip = ipaddress.ip_address(body.ip)
        if ip not in net or ip in (net.network_address, net.broadcast_address):
            raise ValidationFailed(f"{ip} is not an address in {net}.", fields={"ip": [f"Not in {net}."]})
        if any(_host(a) == body.ip for a in n.addresses):
            raise ValidationFailed(
                f"{ip} is the server's own address.", fields={"ip": ["The server's own address."]}
            )
        other = next((f for f in n.fixed if f.mac == body.mac and f.ip != body.ip), None)
        if other is not None:
            raise ValidationFailed(
                f"{body.mac} already has the fixed address {other.ip}.", fields={"mac": [f"Has {other.ip}."]}
            )
        existing = await self.nb.list_all(IPS, {"address": body.ip, "parent": n.network}, cap=5)
        data: dict[str, Any] = {
            "status": "dhcp",
            "dns_name": body.name or "",
            "custom_fields": {MAC_FIELD: body.mac},
        }
        if existing and existing[0].get("assigned_object"):
            # A device documented with this address on its interface, which gets it by DHCP: the usual case.
            # The address stays as documented (status, name); only its MAC address is added.
            await self._check_device_mac(s, existing[0], body.mac)
            data = {"custom_fields": {MAC_FIELD: body.mac}}
            if body.name and not existing[0].get("dns_name"):
                data["dns_name"] = body.name
            await self.nb.patch(f"{IPS}{existing[0]['id']}/", data)
        elif existing:
            await self.nb.patch(f"{IPS}{existing[0]['id']}/", data)
        else:
            await self.nb.post(
                IPS,
                {"address": f"{ip}/{net.prefixlen}", "description": "Fixed DHCP address (Lanvex)", **data},
            )

    async def _check_device_mac(self, s: Server, ip: dict[str, Any], mac: str) -> None:
        """A fixed address on an IP address assigned to an interface: not one of the server's own, and with
        the MAC address that interface has in Lanvex Core (if it has one), which no other device has."""
        assert self.nb is not None
        assigned, kind = ip["assigned_object"], ip.get("assigned_object_type") or "dcim.interface"
        address = _host(ip["address"])
        owner = assigned.get("device") or assigned.get("virtual_machine") or {}
        where = f"{owner.get('name') or 'a device'} {assigned.get('name') or ''}".strip()
        if kind == "dcim.interface" and owner.get("id") == self._device(s):
            raise ValidationFailed(
                f"{address} is {s.name}'s own address on {assigned.get('name')} in {self.nb.name}; the server does "
                "not give itself addresses by DHCP.",
                fields={"ip": ["The server's own address."]},
            )
        path = "virtualization/interfaces/" if kind == "virtualization.vminterface" else INTERFACES
        iface = await self.nb.get(f"{path}{assigned['id']}/")
        known = _macs(iface)
        if known and mac not in known:
            raise ValidationFailed(
                f"{address} is {where}, whose MAC address in {self.nb.name} is {', '.join(sorted(known))}. Give the "
                f"fixed address that MAC address, or correct it on {where} in {self.nb.name}.",
                fields={"mac": [f"{where} has {', '.join(sorted(known))}."]},
            )
        for other_path, other_kind in (
            (INTERFACES, "dcim.interface"),
            ("virtualization/interfaces/", "virtualization.vminterface"),
        ):
            try:
                holders = await self.nb.list_all(other_path, {"mac_address": mac}, cap=10)
            except ValidationFailed:  # a NetBox without that filter
                continue
            for h in holders:
                h_owner = h.get("device") or h.get("virtual_machine") or {}
                if other_kind != kind or h_owner.get("id") != owner.get("id"):
                    raise ValidationFailed(
                        f"{mac} is {h_owner.get('name')} {h.get('name')} in {self.nb.name}, but {address} is {where}.",
                        fields={"mac": [f"{h_owner.get('name')} {h.get('name')} has it."]},
                    )

    async def remove_fixed(self, s: Server, name: str, ip: str) -> None:
        """The address stays documented; it just no longer belongs to one device's MAC address."""
        self._device(s)
        assert self.nb is not None
        n = await self._network(s, name)
        f = next((x for x in n.fixed if x.ip == ip), None)
        if f is None or f.ip_id is None:
            raise NotFound(f"{ip} is not a fixed address on {name}.")
        await self.nb.patch(f"{IPS}{f.ip_id}/", {"custom_fields": {MAC_FIELD: None}})

    async def remove(self, s: Server, name: str) -> list[str]:
        """Remove a network's documentation from the server: its interface, address and DHCP pool. The
        VLAN and the prefix stay; other servers or switches may use them."""
        self._device(s)
        assert self.nb is not None
        n = await self._network(s, name)
        removed = []
        if n.pool and n.pool.ip_range_id:
            await self.nb.delete(f"{RANGES}{n.pool.ip_range_id}/")
            removed.append(f"DHCP pool {n.pool.start} to {n.pool.end}")
        for ip in await self.nb.list_all(IPS, {"interface_id": n.netbox_interface_id}, cap=50):
            await self.nb.delete(f"{IPS}{ip['id']}/")
            removed.append(f"address {ip['address']}")
        await self.nb.delete(f"{INTERFACES}{n.netbox_interface_id}/")
        removed.append(f"interface {name}")
        return removed
