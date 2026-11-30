const IPV4 = /^\d{1,3}(\.\d{1,3}){3}$/;
const LOCAL = new Set(["localhost", "localhost.localdomain", "local", "broadcasthost", "ip6-localhost", "ip6-loopback"]);

/**
 * The domains in a pasted or loaded block list: one per line, or a hosts file (`0.0.0.0 example.com`), an
 * Adblock list (`||example.com^`) or dnsmasq lines (`address=/example.com/`). Comments and local names are
 * left out; Lanvex checks each domain when saving.
 */
export function parseDomains(text: string): string[] {
  const out = new Set<string>();
  const add = (raw: string) => {
    const d = raw.trim().toLowerCase().replace(/^\*?\.+/, "").replace(/\.+$/, "");
    if (d && !LOCAL.has(d) && !IPV4.test(d) && !d.includes(":")) out.add(d);
  };
  for (const raw of text.split(/\r?\n/)) {
    const line = raw.split("#")[0].trim();
    if (!line || line.startsWith("!") || line.startsWith("[")) continue;
    const adblock = /^\|\|([^\^$/]+)/.exec(line);
    if (adblock) {
      add(adblock[1]);
      continue;
    }
    const dnsmasq = /^(?:address|server|local)=\/(.+)\/[^/]*$/.exec(line);
    if (dnsmasq) {
      dnsmasq[1].split("/").forEach(add);
      continue;
    }
    const tokens = line.split(/[\s,;]+/).filter(Boolean);
    const hosts = tokens.length > 1 && (IPV4.test(tokens[0]) || tokens[0].includes(":"));
    (hosts ? tokens.slice(1) : tokens).forEach(add);
  }
  return [...out];
}
