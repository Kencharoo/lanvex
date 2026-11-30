import { describe, expect, it } from "vitest";
import { parseDomains } from "./domains";

describe("parseDomains", () => {
  it("reads plain lists, hosts files, Adblock and dnsmasq lines", () => {
    const text = [
      "# Games",
      "Roblox.com",
      "*.fortnite.com.",
      "0.0.0.0 ads.example.com tracker.example.com # two names",
      "127.0.0.1 localhost",
      ":: ip6-localhost",
      "! Adblock comment",
      "[Adblock Plus 2.0]",
      "||doubleclick.net^$third-party",
      "address=/tiktok.com/instagram.com/",
      "server=/example.org/",
      "roblox.com",
      "",
    ].join("\n");
    expect(parseDomains(text)).toEqual([
      "roblox.com",
      "fortnite.com",
      "ads.example.com",
      "tracker.example.com",
      "doubleclick.net",
      "tiktok.com",
      "instagram.com",
      "example.org",
    ]);
  });

  it("leaves addresses and local names out", () => {
    expect(parseDomains("10.0.0.1\n::1\nlocal\nbroadcasthost")).toEqual([]);
  });
});
