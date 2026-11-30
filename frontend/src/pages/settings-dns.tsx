import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { FileUp, Plus } from "lucide-react";
import * as React from "react";
import { toast } from "sonner";
import { DataTable, type Column } from "@/components/data-table";
import { Section } from "@/components/page";
import { Button } from "@/components/ui/button";
import { Dialog, DialogBody, DialogContent, DialogFooter } from "@/components/ui/dialog";
import { Field, Input, Textarea } from "@/components/ui/form";
import { Notice } from "@/components/ui/misc";
import { api, errorMessage } from "@/lib/api";
import { parseDomains } from "@/lib/domains";
import { fieldError } from "@/lib/hooks";
import type { BlockList } from "@/lib/types";
import { relativeTime } from "@/lib/utils";

export const BLOCK_LISTS_KEY = ["dns-block-lists"];

export function useBlockLists(enabled = true) {
  return useQuery({ queryKey: BLOCK_LISTS_KEY, queryFn: () => api<BlockList[]>("/dns-block-lists"), enabled });
}

/** Named domain lists the networks' DNS filters block by name. */
export function BlockListsSection() {
  const q = useBlockLists();
  const [editing, setEditing] = React.useState<BlockList | "new" | null>(null);
  const columns: Column<BlockList>[] = [
    { key: "name", header: "Name", cell: (b) => <span className="font-medium">{b.name}</span> },
    { key: "description", header: "Description", cell: (b) => b.description || <span className="text-faint">–</span> },
    { key: "domains", header: "Domains", className: "tabular-nums", cell: (b) => b.domains.length },
    {
      key: "updated",
      header: "Changed",
      cell: (b) => (
        <span className="text-muted">
          {relativeTime(b.updated_at)}
          {b.updated_by ? ` by ${b.updated_by}` : ""}
        </span>
      ),
    },
    {
      key: "actions",
      header: <span className="sr-only">Actions</span>,
      className: "w-px whitespace-nowrap text-right",
      cell: (b) => (
        <Button size="sm" variant="ghost" onClick={() => setEditing(b)}>
          Edit
        </Button>
      ),
    },
  ];
  return (
    <Section
      title="DNS block lists"
      description="Used by name in the networks' DNS filters"
      actions={
        <Button size="sm" onClick={() => setEditing("new")}>
          <Plus /> Add list
        </Button>
      }
    >
      <DataTable
        columns={columns}
        rows={q.data}
        rowKey={(b) => b.id}
        loading={q.isPending}
        error={q.error}
        onRetry={() => void q.refetch()}
        empty={<p className="px-3 py-6 text-center text-[13px] text-muted">No block lists</p>}
        dense
      />
      {editing && <BlockListDialog list={editing === "new" ? null : editing} onClose={() => setEditing(null)} />}
    </Section>
  );
}

function BlockListDialog({ list, onClose }: { list: BlockList | null; onClose: () => void }) {
  const qc = useQueryClient();
  const [name, setName] = React.useState(list?.name ?? "");
  const [description, setDescription] = React.useState(list?.description ?? "");
  const [text, setText] = React.useState((list?.domains ?? []).join("\n"));
  const file = React.useRef<HTMLInputElement>(null);
  const domains = React.useMemo(() => parseDomains(text), [text]);
  const done = () => {
    void qc.invalidateQueries({ queryKey: BLOCK_LISTS_KEY });
    void qc.invalidateQueries({ predicate: (query) => query.queryKey[0] === "servers" && query.queryKey[2] === "networks" });
    onClose();
  };
  const save = useMutation({
    mutationFn: () =>
      list
        ? api<BlockList>(`/dns-block-lists/${list.id}`, { method: "PUT", body: { description, domains } })
        : api<BlockList>("/dns-block-lists", { method: "POST", body: { name, description, domains } }),
    onSuccess: done,
  });
  const remove = useMutation({
    mutationFn: () => api(`/dns-block-lists/${list?.id}`, { method: "DELETE" }),
    onSuccess: done,
    onError: (e) => toast.error(errorMessage(e)),
  });
  const load = async (f: File | undefined) => {
    if (!f) return;
    const loaded = await f.text();
    setText((t) => (t.trim() ? `${t.trimEnd()}\n${loaded}` : loaded));
  };
  return (
    <Dialog open onOpenChange={(o) => !o && onClose()}>
      <DialogContent title={list ? `Edit ${list.name}` : "Add block list"} width="max-w-xl">
        <form
          onSubmit={(e) => {
            e.preventDefault();
            save.mutate();
          }}
        >
          <DialogBody>
            {save.error && !fieldError(save.error, "name", "domains") && <Notice tone="danger">{errorMessage(save.error)}</Notice>}
            <div className="grid gap-3 sm:grid-cols-2">
              <Field label="Name" htmlFor="bl-name" error={fieldError(save.error, "name")} hint={list ? "Networks use the list by this name" : undefined}>
                <Input id="bl-name" value={name} onChange={(e) => setName(e.target.value)} required maxLength={64} disabled={!!list} />
              </Field>
              <Field label="Description" htmlFor="bl-description" optional>
                <Input id="bl-description" value={description} onChange={(e) => setDescription(e.target.value)} maxLength={200} />
              </Field>
            </div>
            <Field
              label="Domains"
              htmlFor="bl-domains"
              error={fieldError(save.error, "domains")}
              hint={`${domains.length} ${domains.length === 1 ? "domain" : "domains"}, each with every name below it · one per line, or a hosts file or Adblock list`}
            >
              <Textarea id="bl-domains" className="addr min-h-48" placeholder={"roblox.com\nfortnite.com"} value={text} onChange={(e) => setText(e.target.value)} />
            </Field>
            <div>
              <input ref={file} type="file" accept=".txt,.list,.hosts,.conf,text/plain" className="hidden" onChange={(e) => void load(e.target.files?.[0])} />
              <Button type="button" size="sm" variant="secondary" onClick={() => file.current?.click()}>
                <FileUp /> Add from file
              </Button>
            </div>
          </DialogBody>
          <DialogFooter>
            {list && (
              <Button type="button" variant="danger-outline" className="mr-auto" loading={remove.isPending} onClick={() => remove.mutate()}>
                Delete
              </Button>
            )}
            <Button type="button" variant="ghost" onClick={onClose}>
              Cancel
            </Button>
            <Button type="submit" variant="primary" loading={save.isPending} disabled={domains.length > 5000}>
              Save
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
