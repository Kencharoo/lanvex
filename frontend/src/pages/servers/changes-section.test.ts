import { describe, expect, it } from "vitest";
import type { HostFacts, HostInterface } from "@/lib/types";
import { isProtected, memberCandidates } from "./changes-section";

describe("isProtected", () => {
  it("matches names and shell-style patterns as the server does", () => {
    expect(isProtected("vlan-bw", ["vlan-*"])).toBe(true);
    expect(isProtected("eno1", ["vlan-*", "eno1"])).toBe(true);
    expect(isProtected("eno10", ["eno?"])).toBe(false);
    expect(isProtected("br0", ["br[01]"])).toBe(true);
    expect(isProtected("eth0.10", ["eth0"])).toBe(false);
    expect(isProtected("eth0", [])).toBe(false);
  });
});

describe("memberCandidates", () => {
  const iface = (name: string, extra: Partial<HostInterface> = {}) =>
    ({ name, kind: "ethernet", master: null, parent: null, addresses: [], ...extra }) as unknown as HostInterface;
  it("offers Ethernet interfaces, with the addresses a bridge would take over", () => {
    const facts = {
      interfaces: [
        iface("eth0", { addresses: [{ address: "172.30.0.11/24", scope: "global" }, { address: "fe80::1/64", scope: "link" }] as HostInterface["addresses"] }),
        iface("eth1"),
        iface("eth2", { master: "br0" }),
        iface("eth3"),
        iface("eth3.50", { kind: "vlan", parent: "eth3" }),
        iface("vlan-bw"),
        iface("br0", { kind: "bridge" }),
      ],
    } as unknown as HostFacts;
    expect(memberCandidates(facts, ["vlan-*"])).toEqual([
      { name: "eth0", addresses: ["172.30.0.11/24"] },
      { name: "eth1", addresses: [] },
    ]);
  });
});
