import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Cable, ExternalLink, MoreHorizontal, Pencil, Plus, RefreshCw, Trash2 } from "lucide-react";
import * as React from "react";
import { Link, useNavigate, useParams } from "react-router";
import { toast } from "sonner";
import { DataTable, type Column } from "@/components/data-table";
import { PageHeader, Section } from "@/components/page";
import { Button } from "@/components/ui/button";
import { Dialog, DialogBody, DialogContent, DialogFooter } from "@/components/ui/dialog";
import { Checkbox, Field, Input, Select } from "@/components/ui/form";
import { Badge, EmptyState, Menu, MenuContent, MenuItem, MenuSeparator, MenuTrigger, Notice, Skeleton } from "@/components/ui/misc";
import { useSession } from "@/app/session";
import { api, errorMessage } from "@/lib/api";
import { fieldError } from "@/lib/hooks";
import { useNetBoxLabel } from "@/lib/system";
import type { PortFinding, SnmpCredentials, Switch, SwitchChangeDetail, SwitchChanges, SwitchDetail, SwitchFacts, SwitchPort } from "@/lib/types";
import { absoluteTime, relativeTime } from "@/lib/utils";
import { ChangeStatusBadge } from "../changes/shared";
import { PlanDialog } from "../discovery";
import { DevicePicker, EMPTY_SNMP, EndpointLine, PortStatusBadge, SnmpForm, SwitchStatusBadge, snmpComplete, snmpLabel, snmpPayload, speed, uptime } from "./shared";

export function SwitchDetailPage() {
  const { id = "" } = useParams();
  const { isAdmin } = useSession();
  const navigate = useNavigate();
  const qc = useQueryClient();
  const [dialog, setDialog] = React.useState<null | "edit" | "delete">(null);
  const q = useQuery({ queryKey: ["switches", id], queryFn: () => api<SwitchDetail>(`/switches/${id}`) });
  const changes = useQuery({ queryKey: ["switches", id, "changes"], queryFn: () => api<SwitchChanges>(`/switches/${id}/changes`) });
  const read = useMutation({
    mutationFn: () => api<SwitchDetail>(`/switches/${id}/read`, { method: "POST" }),
    onSuccess: (d) => {
      qc.setQueryData(["switches", id], d);
      void qc.invalidateQueries({ queryKey: ["switches"], exact: true });
      void qc.invalidateQueries({ queryKey: ["discovery"] });
      if (d.last_status === "ok") toast.success(`Read ${d.name}`);
      else toast.error(d.last_status_message ?? "Reading the switch failed.");
    },
    onError: (e) => toast.error(errorMessage(e)),
  });
  const changeable = isAdmin && !!changes.data?.automation_enabled && !!changes.data.changes_enabled && !changes.data.open;
  const s = q.data;

  if (q.error) {
    return (
      <>
        <PageHeader crumbs={[{ label: "Switches", to: "/switches" }, { label: "Not found" }]} title="Switch" />
        <Notice tone="danger">{errorMessage(q.error)}</Notice>
      </>
    );
  }

  return (
    <>
      <PageHeader
        crumbs={[{ label: "Switches", to: "/switches" }, { label: s?.name ?? "…" }]}
        title={s ? s.name : <Skeleton className="h-6 w-48" />}
        description={
          s && (
            <span className="flex flex-wrap items-center gap-2">
              <span className="addr">
                {s.address}
                {s.port !== 161 ? `:${s.port}` : ""}
              </span>
              <SwitchStatusBadge status={s.last_status} />
              {s.description && <span>{s.description}</span>}
            </span>
          )
        }
        actions={
          s &&
          isAdmin && (
            <>
              <Button variant="primary" onClick={() => read.mutate()} loading={read.isPending}>
                <RefreshCw /> Read now
              </Button>
              <Menu>
                <MenuTrigger asChild>
                  <Button size="icon" variant="secondary" aria-label="Switch actions">
                    <MoreHorizontal />
                  </Button>
                </MenuTrigger>
                <MenuContent>
                  <MenuItem onSelect={() => setDialog("edit")}>
                    <Pencil /> Edit
                  </MenuItem>
                  <MenuSeparator />
                  <MenuItem danger onSelect={() => setDialog("delete")}>
                    <Trash2 /> Remove switch
                  </MenuItem>
                </MenuContent>
              </Menu>
            </>
          )
        }
      />

      {changes.data?.open && (
        <Notice
          title={`Change #${changes.data.open.number}: ${changes.data.open.summary}`}
          className="mb-6"
          action={
            <Button size="sm" variant="secondary" asChild>
              <Link to={`/changes/switch/${changes.data.open.id}`}>Open</Link>
            </Button>
          }
        >
          <ChangeStatusBadge status={changes.data.open.status} />
        </Notice>
      )}

      {s && s.last_status && s.last_status !== "ok" && (
        <Notice tone="danger" title="Last read failed" className="mb-6">
          {s.last_status_message} {s.last_checked_at && <span className="text-faint">({relativeTime(s.last_checked_at)})</span>}
        </Notice>
      )}

      {q.isPending ? (
        <Skeleton className="h-40 w-full" />
      ) : !s?.facts ? (
        <div className="rounded-[var(--radius-panel)] border border-line bg-surface">
          <EmptyState
            icon={RefreshCw}
            title="Not read yet"
            action={isAdmin && <Button variant="primary" onClick={() => read.mutate()} loading={read.isPending}>Read now</Button>}
          >
            Read-only SNMP requests.
          </EmptyState>
        </div>
      ) : (
        <div className="grid gap-8">
          <p className="-mt-2 text-xs text-muted">
            {s.last_status !== "ok" ? "Last successful read" : "Read"} {relativeTime(s.facts.collected_at)} ({absoluteTime(s.facts.collected_at)})
          </p>
          <Summary sw={s} facts={s.facts} />
          {s.facts.notes.length > 0 && (
            <Notice tone="info">
              <ul className="list-disc pl-4">
                {s.facts.notes.map((n) => (
                  <li key={n}>{n}</li>
                ))}
              </ul>
            </Notice>
          )}
          <PortsSection sw={s} facts={s.facts} changeable={changeable} />
          <VlansSection sw={s} facts={s.facts} changeable={changeable} />
        </div>
      )}

      {s && <EditDialog sw={s} open={dialog === "edit"} onClose={() => setDialog(null)} />}
      {s && (
        <DeleteDialog
          sw={s}
          open={dialog === "delete"}
          onClose={() => setDialog(null)}
          onDeleted={() => {
            void qc.invalidateQueries({ queryKey: ["switches"] });
            navigate("/switches");
          }}
        />
      )}
    </>
  );
}

function Summary({ sw, facts }: { sw: SwitchDetail; facts: SwitchFacts }) {
  const nbName = useNetBoxLabel();
  const sys = facts.system;
  const items: { label: string; value: React.ReactNode; sub?: React.ReactNode }[] = [
    {
      label: "Model",
      value: <span className="line-clamp-2 text-[13px]" title={sys.description ?? undefined}>{sys.description?.split("\n")[0] ?? "—"}</span>,
      sub: sys.name && <span className="addr">{sys.name}</span>,
    },
    { label: "Up for", value: uptime(sys.uptime_seconds) ?? "—", sub: sys.location },
    {
      label: nbName,
      value: sw.netbox ? (
        sw.netbox.url ? (
          <a href={sw.netbox.url} target="_blank" rel="noreferrer" className="inline-flex items-center gap-1 hover:underline">
            {sw.netbox.name ?? `Device ${sw.netbox.id}`} <ExternalLink className="size-3" />
          </a>
        ) : (
          (sw.netbox.name ?? `Device ${sw.netbox.id}`)
        )
      ) : (
        <span className="text-faint">Not linked</span>
      ),
      sub: !sw.netbox && "Link it to compare ports with cables",
    },
    { label: "Access", value: <span className="text-[13px]">{snmpLabel(sw.snmp)}</span>, sub: sw.read_interval ? `Read every ${sw.read_interval} min` : "Not read on a schedule" },
  ];
  return (
    <div className="grid grid-cols-1 overflow-hidden rounded-[var(--radius-panel)] border border-line bg-surface sm:grid-cols-2 xl:grid-cols-4">
      {items.map((it) => (
        <div key={it.label} className="border-b border-line px-4 py-3 last:border-b-0 sm:border-r xl:border-b-0 xl:last:border-r-0">
          <p className="text-xs text-muted">{it.label}</p>
          <div className="mt-0.5 text-[15px] font-medium">{it.value}</div>
          {it.sub && <p className="text-xs text-muted">{it.sub}</p>}
        </div>
      ))}
    </div>
  );
}

function vlanText(p: SwitchPort): React.ReactNode {
  if (!p.untagged.length && !p.tagged.length) return p.pvid ? `${p.pvid}` : null;
  const tagged = p.tagged.length > 6 ? `${p.tagged.length} tagged` : p.tagged.join(", ");
  return (
    <span title={p.tagged.length ? `Tagged: ${p.tagged.join(", ")}` : undefined}>
      {p.untagged.join(", ") || "—"}
      {p.tagged.length > 0 && <span className="text-muted"> + {tagged}</span>}
    </span>
  );
}

/** A port whose VLANs Lanvex may change: a physical port of the bridge, not in a LAG, not to another switch. */
function vlanChangeable(p: SwitchPort, f: PortFinding | undefined): boolean {
  return p.kind === "ethernet" && p.lag == null && p.bridge_port != null && !f?.uplink;
}

function PortsSection({ sw, facts, changeable }: { sw: SwitchDetail; facts: SwitchFacts; changeable: boolean }) {
  const { isAdmin } = useSession();
  const nbName = useNetBoxLabel();
  const [all, setAll] = React.useState(false);
  const [recordKey, setRecordKey] = React.useState<string | null>(null);
  const [vlanPort, setVlanPort] = React.useState<SwitchPort | null>(null);
  const [describing, setDescribing] = React.useState<SwitchPort | null>(null);
  const findings = new Map<number, PortFinding>(sw.findings.map((f) => [f.if_index, f]));
  const byIndex = new Map(facts.ports.map((p) => [p.index, p]));
  const rows = facts.ports.filter((p) => all || p.kind === "ethernet" || p.kind === "lag" || findings.has(p.index));
  const columns: Column<SwitchPort>[] = [
    {
      key: "port",
      header: "Port",
      cell: (p) => (
        <span className="grid">
          <span className="inline-flex items-center gap-1 font-medium">
            {p.name}
            {changeable && (
              <Button size="icon-sm" variant="ghost" aria-label={`Change description of ${p.name}`} title="Change description" onClick={() => setDescribing(p)}>
                <Pencil />
              </Button>
            )}
          </span>
          <span className="text-xs text-muted">
            {[p.alias, p.kind === "lag" ? "Link aggregation" : null, p.lag ? `in ${byIndex.get(p.lag)?.name ?? p.lag}` : null, findings.get(p.index)?.uplink ? "uplink" : null]
              .filter(Boolean)
              .join(" · ")}
          </span>
        </span>
      ),
    },
    {
      key: "state",
      header: "State",
      cell: (p) => (
        <span className="grid gap-0.5">
          <span>{p.admin_up === false ? <Badge>Disabled</Badge> : p.oper_up ? <Badge tone="ok">Up</Badge> : <Badge tone="neutral">Down</Badge>}</span>
          {p.oper_up && speed(p.speed_mbps) && <span className="text-xs text-muted">{speed(p.speed_mbps)}</span>}
        </span>
      ),
    },
    {
      key: "vlan",
      header: "VLANs",
      cell: (p) => (
        <span className="inline-flex items-center gap-1">
          {vlanText(p) ?? <span className="text-faint">—</span>}
          {changeable && vlanChangeable(p, findings.get(p.index)) && (
            <Button size="icon-sm" variant="ghost" aria-label={`Change VLANs of ${p.name}`} title="Change VLANs" onClick={() => setVlanPort(p)}>
              <Pencil />
            </Button>
          )}
        </span>
      ),
    },
    {
      key: "seen",
      header: "Connected",
      cell: (p) => {
        const f = findings.get(p.index);
        if (!f || !f.endpoints.length) return <span className="text-faint">—</span>;
        return (
          <span className="grid gap-1">
            {f.endpoints.slice(0, 4).map((e, i) => (
              <EndpointLine key={`${e.via}-${e.mac ?? e.name}-${i}`} e={e} />
            ))}
            {f.endpoints.length > 4 && <span className="text-xs text-muted">and {f.endpoints.length - 4} more</span>}
          </span>
        );
      },
    },
    {
      key: "cable",
      header: `In ${nbName}`,
      cell: (p) => {
        const f = findings.get(p.index);
        if (!f) return null;
        return (
          <span className="grid max-w-sm gap-1">
            <span>
              <PortStatusBadge status={f.status} />
            </span>
            {f.documented && f.status !== "documented" && <span className="text-xs text-muted">Recorded: {f.documented}</span>}
            {f.problem && <span className="text-xs text-muted">{f.problem}</span>}
            {isAdmin && f.status === "undocumented" && !f.problem && (
              <span>
                <Button size="sm" variant="secondary" onClick={() => setRecordKey(f.key)}>
                  <Cable /> Record cable…
                </Button>
              </span>
            )}
          </span>
        );
      },
    },
  ];
  return (
    <Section
      title="Ports"
      actions={<Checkbox id="sw-all-ifaces" label="All interfaces" checked={all} onChange={(e) => setAll(e.target.checked)} />}
    >
      {sw.findings_error && <Notice tone="warn">{sw.findings_error}</Notice>}
      <DataTable dense columns={columns} rows={rows} rowKey={(p) => p.index} empty={<p className="p-4 text-[13px] text-muted">No ports.</p>} />
      <PlanDialog
        open={recordKey !== null}
        onClose={() => setRecordKey(null)}
        endpoint="/discovery/ports/record"
        items={recordKey ? [recordKey] : []}
        title={`Record a cable in ${nbName}`}
        description="Added as a connected cable."
        refresh={["switches", sw.id]}
      />
      <VlanDialog sw={sw} facts={facts} port={vlanPort} onClose={() => setVlanPort(null)} />
      <DescriptionDialog sw={sw} port={describing} onClose={() => setDescribing(null)} />
    </Section>
  );
}

/** Choose a port's VLANs; Lanvex reads the port, checks the change and shows the writes for approval. */
function VlanDialog({ sw, facts, port, onClose }: { sw: SwitchDetail; facts: SwitchFacts; port: SwitchPort | null; onClose: () => void }) {
  const navigate = useNavigate();
  const qc = useQueryClient();
  const [untagged, setUntagged] = React.useState("");
  const [tagged, setTagged] = React.useState<Set<number>>(new Set());
  React.useEffect(() => {
    if (!port) return;
    setUntagged(String(port.untagged[0] ?? port.pvid ?? ""));
    setTagged(new Set(port.tagged));
    prepare.reset();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [port]);
  const prepare = useMutation({
    mutationFn: () =>
      api<SwitchChangeDetail>(`/switches/${sw.id}/ports/${port!.index}/vlans`, {
        method: "POST",
        body: { untagged: Number(untagged), tagged: [...tagged].filter((v) => v !== Number(untagged)).sort((a, b) => a - b) },
      }),
    onSuccess: (c) => {
      void qc.invalidateQueries({ queryKey: ["switches", sw.id, "changes"] });
      onClose();
      navigate(`/changes/switch/${c.id}`);
    },
  });
  const label = (v: { id: number; name: string | null }) => (v.name ? `${v.id} · ${v.name}` : String(v.id));
  const others = facts.vlans.filter((v) => String(v.id) !== untagged);
  return (
    <Dialog open={port !== null} onOpenChange={(o) => !o && onClose()}>
      <DialogContent title={port ? `VLANs of ${port.name}` : "VLANs"} description={port ? `Now: ${vlanSummary(port)}` : undefined}>
        <form
          onSubmit={(e) => {
            e.preventDefault();
            prepare.mutate();
          }}
        >
          <DialogBody>
            <Field label="Untagged VLAN (PVID)" htmlFor="pv-untagged">
              <Select id="pv-untagged" value={untagged} onChange={(e) => setUntagged(e.target.value)}>
                {untagged === "" && <option value="">Choose…</option>}
                {facts.vlans.map((v) => (
                  <option key={v.id} value={v.id}>
                    {label(v)}
                  </option>
                ))}
              </Select>
            </Field>
            {others.length > 0 && (
              <fieldset className="grid gap-1.5">
                <legend className="mb-1.5 text-[13px] font-medium">Tagged VLANs</legend>
                <div className="grid max-h-48 grid-cols-2 gap-x-4 gap-y-1.5 overflow-y-auto sm:grid-cols-3">
                  {others.map((v) => (
                    <Checkbox
                      key={v.id}
                      id={`pv-tagged-${v.id}`}
                      label={label(v)}
                      checked={tagged.has(v.id)}
                      onChange={(e) => {
                        const next = new Set(tagged);
                        if (e.target.checked) next.add(v.id);
                        else next.delete(v.id);
                        setTagged(next);
                      }}
                    />
                  ))}
                </div>
              </fieldset>
            )}
            {prepare.error && <Notice tone="danger">{errorMessage(prepare.error)}</Notice>}
          </DialogBody>
          <DialogFooter>
            <Button type="button" onClick={onClose}>
              Cancel
            </Button>
            <Button type="submit" variant="primary" disabled={untagged === ""} loading={prepare.isPending}>
              Preview change
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

function vlanSummary(p: SwitchPort): string {
  const parts = [p.untagged.length ? `untagged ${p.untagged.join(", ")}` : null, p.tagged.length ? `tagged ${p.tagged.join(", ")}` : null].filter(Boolean);
  return parts.join(", ") || (p.pvid ? `PVID ${p.pvid}` : "no VLAN");
}

/** Prepares a switch change and opens it, where it is approved. */
function usePrepare(sw: SwitchDetail, path: string, onDone: () => void) {
  const navigate = useNavigate();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: object) => api<SwitchChangeDetail>(`/switches/${sw.id}/${path}`, { method: "POST", body }),
    onSuccess: (c) => {
      void qc.invalidateQueries({ queryKey: ["switches", sw.id, "changes"] });
      onDone();
      navigate(`/changes/switch/${c.id}`);
    },
  });
}

function DescriptionDialog({ sw, port, onClose }: { sw: SwitchDetail; port: SwitchPort | null; onClose: () => void }) {
  const [text, setText] = React.useState("");
  const prepare = usePrepare(sw, `ports/${port?.index}/description`, onClose);
  React.useEffect(() => {
    if (port) setText(port.alias ?? "");
    prepare.reset();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [port]);
  return (
    <Dialog open={port !== null} onOpenChange={(o) => !o && onClose()}>
      <DialogContent title={port ? `Description of ${port.name}` : "Description"}>
        <form
          onSubmit={(e) => {
            e.preventDefault();
            prepare.mutate({ description: text });
          }}
        >
          <DialogBody>
            <Field label="Description" htmlFor="port-description" error={fieldError(prepare.error, "description")}>
              <Input id="port-description" value={text} maxLength={64} onChange={(e) => setText(e.target.value)} autoFocus />
            </Field>
            {prepare.error && !fieldError(prepare.error, "description") && <Notice tone="danger">{errorMessage(prepare.error)}</Notice>}
          </DialogBody>
          <DialogFooter>
            <Button type="button" onClick={onClose}>
              Cancel
            </Button>
            <Button type="submit" variant="primary" loading={prepare.isPending}>
              Preview change
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

type VlanEdit = { action: "create" } | { action: "rename" | "delete"; vlan: { id: number; name: string | null } };

function VlansSection({ sw, facts, changeable }: { sw: SwitchDetail; facts: SwitchFacts; changeable: boolean }) {
  const [edit, setEdit] = React.useState<VlanEdit | null>(null);
  if (!facts.vlans.length && !changeable) return null;
  const count = (vid: number, key: "untagged" | "tagged") => facts.ports.filter((p) => p[key].includes(vid)).length;
  const columns: Column<SwitchFacts["vlans"][number]>[] = [
    { key: "id", header: "VLAN", cell: (v) => <span className="tabular-nums font-medium">{v.id}</span> },
    { key: "name", header: "Name", cell: (v) => v.name ?? <span className="text-faint">—</span> },
    { key: "untagged", header: "Untagged ports", cell: (v) => <span className="tabular-nums">{count(v.id, "untagged")}</span> },
    { key: "tagged", header: "Tagged ports", cell: (v) => <span className="tabular-nums">{count(v.id, "tagged")}</span> },
  ];
  if (changeable) {
    columns.push({
      key: "actions",
      header: <span className="sr-only">Actions</span>,
      headerClassName: "w-10",
      cell: (v) => (
        <Menu>
          <MenuTrigger asChild>
            <Button size="icon" variant="ghost" aria-label={`Actions for VLAN ${v.id}`}>
              <MoreHorizontal />
            </Button>
          </MenuTrigger>
          <MenuContent align="end">
            <MenuItem onSelect={() => setEdit({ action: "rename", vlan: v })}>
              <Pencil /> Rename…
            </MenuItem>
            <MenuItem danger disabled={v.id === 1} onSelect={() => setEdit({ action: "delete", vlan: v })}>
              <Trash2 /> Delete…
            </MenuItem>
          </MenuContent>
        </Menu>
      ),
    });
  }
  return (
    <Section
      title="VLANs"
      actions={
        changeable && (
          <Button size="sm" variant="secondary" onClick={() => setEdit({ action: "create" })}>
            <Plus /> Add VLAN
          </Button>
        )
      }
    >
      <DataTable dense columns={columns} rows={facts.vlans} rowKey={(v) => v.id} empty={<p className="p-4 text-[13px] text-muted">No VLANs.</p>} />
      <VlanEditDialog sw={sw} facts={facts} edit={edit} onClose={() => setEdit(null)} />
    </Section>
  );
}

function VlanEditDialog({ sw, facts, edit, onClose }: { sw: SwitchDetail; facts: SwitchFacts; edit: VlanEdit | null; onClose: () => void }) {
  const [id, setId] = React.useState("");
  const [name, setName] = React.useState("");
  const [tagged, setTagged] = React.useState<Set<number>>(new Set());
  const prepare = usePrepare(sw, "vlans", onClose);
  React.useEffect(() => {
    setId("");
    setName(edit && edit.action !== "create" ? (edit.vlan.name ?? "") : "");
    setTagged(new Set());
    prepare.reset();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [edit]);
  const trunks = facts.ports.filter((p) => (p.kind === "ethernet" || p.kind === "lag") && !p.lag && p.bridge_port != null);
  const title = !edit ? "" : edit.action === "create" ? "Add VLAN" : edit.action === "rename" ? `Rename VLAN ${edit.vlan.id}` : `Delete VLAN ${edit.vlan.id}`;
  const vlan = edit?.action === "create" ? Number(id) : edit?.vlan.id;
  const valid = edit?.action !== "create" || (/^\d{1,4}$/.test(id) && Number(id) >= 1 && Number(id) <= 4094);
  return (
    <Dialog open={edit !== null} onOpenChange={(o) => !o && onClose()}>
      <DialogContent title={title} description={edit?.action === "delete" ? "Only a VLAN no port carries can be deleted." : undefined}>
        <form
          onSubmit={(e) => {
            e.preventDefault();
            if (!edit) return;
            prepare.mutate({ action: edit.action, vlan, name: edit.action === "delete" ? null : name, tagged: edit.action === "create" ? [...tagged] : [] });
          }}
        >
          <DialogBody>
            {edit?.action === "create" && (
              <Field label="VLAN ID" htmlFor="vlan-id" error={fieldError(prepare.error, "vlan")}>
                <Input id="vlan-id" inputMode="numeric" className="w-32 tabular-nums" value={id} onChange={(e) => setId(e.target.value.trim())} autoFocus />
              </Field>
            )}
            {edit?.action !== "delete" && (
              <Field label="Name" htmlFor="vlan-name" error={fieldError(prepare.error, "name")}>
                <Input id="vlan-name" value={name} maxLength={32} onChange={(e) => setName(e.target.value)} autoFocus={edit?.action === "rename"} />
              </Field>
            )}
            {edit?.action === "create" && trunks.length > 0 && (
              <fieldset className="grid gap-1.5">
                <legend className="mb-1.5 text-[13px] font-medium">Tagged on</legend>
                <div className="grid max-h-48 grid-cols-2 gap-x-4 gap-y-1.5 overflow-y-auto sm:grid-cols-3">
                  {trunks.map((p) => (
                    <Checkbox
                      key={p.index}
                      id={`vlan-tagged-${p.index}`}
                      label={p.alias ? `${p.name} · ${p.alias}` : p.name}
                      checked={tagged.has(p.index)}
                      onChange={(e) => {
                        const next = new Set(tagged);
                        if (e.target.checked) next.add(p.index);
                        else next.delete(p.index);
                        setTagged(next);
                      }}
                    />
                  ))}
                </div>
              </fieldset>
            )}
            {prepare.error && !fieldError(prepare.error, "vlan") && !fieldError(prepare.error, "name") && <Notice tone="danger">{errorMessage(prepare.error)}</Notice>}
          </DialogBody>
          <DialogFooter>
            <Button type="button" onClick={onClose}>
              Cancel
            </Button>
            <Button type="submit" variant={edit?.action === "delete" ? "danger" : "primary"} disabled={!valid} loading={prepare.isPending}>
              Preview change
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

const INTERVALS: [string, string][] = [
  ["", "Default"],
  ["5", "Every 5 minutes"],
  ["15", "Every 15 minutes"],
  ["60", "Every hour"],
  ["1440", "Once a day"],
  ["0", "Off"],
];

function EditDialog({ sw, open, onClose }: { sw: Switch; open: boolean; onClose: () => void }) {
  const qc = useQueryClient();
  const [form, setForm] = React.useState({ name: "", description: "", address: "", port: "161", interval: "" });
  const [device, setDevice] = React.useState<{ id: number; name: string | null } | null>(null);
  const [replace, setReplace] = React.useState(false);
  const [creds, setCreds] = React.useState<Required<SnmpCredentials>>(EMPTY_SNMP);
  const [allow, setAllow] = React.useState(false);
  const [ownWrite, setOwnWrite] = React.useState(false);
  const [replaceWrite, setReplaceWrite] = React.useState(false);
  const [writeCreds, setWriteCreds] = React.useState<Required<SnmpCredentials>>(EMPTY_SNMP);
  React.useEffect(() => {
    if (!open) return;
    setAllow(sw.changes_enabled);
    setOwnWrite(!!sw.write_snmp);
    setReplaceWrite(false);
    const w = sw.write_snmp ?? sw.snmp;
    setWriteCreds({ ...EMPTY_SNMP, version: w.version, username: w.username ?? "", auth_protocol: w.auth_protocol ?? "sha", priv_protocol: w.priv_protocol ?? "aes" });
    setForm({
      name: sw.name,
      description: sw.description,
      address: sw.address,
      port: String(sw.port),
      interval: sw.read_interval_minutes == null ? "" : String(sw.read_interval_minutes),
    });
    setDevice(sw.netbox ? { id: sw.netbox.id, name: sw.netbox.name } : null);
    setReplace(false);
    setCreds({ ...EMPTY_SNMP, version: sw.snmp.version, username: sw.snmp.username ?? "", auth_protocol: sw.snmp.auth_protocol ?? "sha", priv_protocol: sw.snmp.priv_protocol ?? "aes" });
  }, [open, sw]);
  const save = useMutation({
    mutationFn: () =>
      api<Switch>(`/switches/${sw.id}`, {
        method: "PATCH",
        body: {
          name: form.name.trim(),
          description: form.description.trim(),
          address: form.address.trim(),
          port: Number(form.port),
          netbox_device_id: device?.id ?? null,
          read_interval_minutes: form.interval === "" ? null : Number(form.interval),
          ...(replace ? { credentials: snmpPayload(creds) } : {}),
          changes_enabled: allow,
          ...(!ownWrite && sw.write_snmp ? { write_credentials: null } : {}),
          ...(ownWrite && (!sw.write_snmp || replaceWrite) ? { write_credentials: snmpPayload(writeCreds) } : {}),
        },
      }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ["switches"] });
      void qc.invalidateQueries({ queryKey: ["discovery"] });
      toast.success("Saved");
      onClose();
    },
  });
  const err = (f: string) => fieldError(save.error, f);
  return (
    <Dialog open={open} onOpenChange={(o) => !o && onClose()}>
      <DialogContent title={`Edit ${sw.name}`} width="max-w-[640px]">
        <form
          onSubmit={(e) => {
            e.preventDefault();
            save.mutate();
          }}
        >
          <DialogBody>
            <div className="grid gap-4 sm:grid-cols-2">
              <Field label="Name" htmlFor="esw-name" error={err("name")}>
                <Input id="esw-name" value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} maxLength={100} />
              </Field>
              <Field label="Description" htmlFor="esw-desc" optional error={err("description")}>
                <Input id="esw-desc" value={form.description} onChange={(e) => setForm({ ...form, description: e.target.value })} maxLength={200} />
              </Field>
            </div>
            <div className="grid gap-4 sm:grid-cols-[1fr_6rem_12rem]">
              <Field label="Address" htmlFor="esw-address" error={err("address")}>
                <Input id="esw-address" className="addr" value={form.address} onChange={(e) => setForm({ ...form, address: e.target.value })} spellCheck={false} />
              </Field>
              <Field label="Port" htmlFor="esw-port" error={err("port")}>
                <Input id="esw-port" className="addr" inputMode="numeric" value={form.port} onChange={(e) => setForm({ ...form, port: e.target.value.replace(/\D/g, "") })} />
              </Field>
              <Field label="Scheduled reads" htmlFor="esw-interval">
                <Select id="esw-interval" value={form.interval} onChange={(e) => setForm({ ...form, interval: e.target.value })}>
                  {INTERVALS.map(([v, l]) => (
                    <option key={v} value={v}>
                      {l}
                    </option>
                  ))}
                </Select>
              </Field>
            </div>
            <DevicePicker value={device} onChange={setDevice} />
            <Checkbox id="esw-replace" label="Change SNMP credentials" checked={replace} onChange={(e) => setReplace(e.target.checked)} />
            {replace && <SnmpForm value={creds} onChange={setCreds} />}
            <div className="grid gap-3 border-t border-line pt-4">
              <Checkbox id="esw-allow" label="Allow VLAN changes from Lanvex" checked={allow} onChange={(e) => setAllow(e.target.checked)} />
              {allow && (
                <>
                  <Checkbox id="esw-own-write" label="Separate credentials for changes" checked={ownWrite} onChange={(e) => setOwnWrite(e.target.checked)} />
                  {ownWrite && sw.write_snmp && (
                    <p className="flex flex-wrap items-center gap-3 text-[13px] text-muted">
                      {snmpLabel(sw.write_snmp)}
                      <Checkbox id="esw-replace-write" label="Replace" checked={replaceWrite} onChange={(e) => setReplaceWrite(e.target.checked)} />
                    </p>
                  )}
                  {ownWrite && (!sw.write_snmp || replaceWrite) && <SnmpForm value={writeCreds} onChange={setWriteCreds} idPrefix="esw-w" />}
                </>
              )}
            </div>
            {save.error && !err("name") && !err("address") && <Notice tone="danger">{errorMessage(save.error)}</Notice>}
          </DialogBody>
          <DialogFooter>
            <Button type="button" onClick={onClose}>
              Cancel
            </Button>
            <Button type="submit" variant="primary" loading={save.isPending} disabled={!form.name.trim() || !form.address.trim() || (replace && !snmpComplete(creds)) || (allow && ownWrite && (!sw.write_snmp || replaceWrite) && !snmpComplete(writeCreds))}>
              Save
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

function DeleteDialog({ sw, open, onClose, onDeleted }: { sw: Switch; open: boolean; onClose: () => void; onDeleted: () => void }) {
  const [confirm, setConfirm] = React.useState("");
  React.useEffect(() => setConfirm(""), [open]);
  const del = useMutation({
    mutationFn: () => api(`/switches/${sw.id}`, { method: "DELETE" }),
    onSuccess: () => {
      toast.success(`Removed ${sw.name}`);
      onClose();
      onDeleted();
    },
  });
  return (
    <Dialog open={open} onOpenChange={(o) => !o && onClose()}>
      <DialogContent title={`Remove ${sw.name}?`} description="Its credentials and what was read from it are deleted. The switch itself is not touched." role="alertdialog">
        <form
          onSubmit={(e) => {
            e.preventDefault();
            if (confirm === sw.name) del.mutate();
          }}
        >
          <DialogBody>
            <Field label={`Type ${sw.name} to confirm`} htmlFor="del-sw">
              <Input id="del-sw" value={confirm} onChange={(e) => setConfirm(e.target.value)} autoComplete="off" autoFocus />
            </Field>
            {del.error && <Notice tone="danger">{errorMessage(del.error)}</Notice>}
          </DialogBody>
          <DialogFooter>
            <Button type="button" onClick={onClose}>
              Cancel
            </Button>
            <Button type="submit" variant="danger" disabled={confirm !== sw.name} loading={del.isPending}>
              Remove switch
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
