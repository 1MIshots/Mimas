import { describe, expect, it } from "vitest";
import { nodeState } from "./nodeState";
import { type Node } from "./api";

const cert = { serial: "01", issued_at: "2026-12-01T00:00:00Z", not_after: "2027-03-01T00:00:00Z" };
const base: Node = {
  id: "n1", name: "eu-1", created_at: "2026-12-01T00:00:00Z", online: false, last_seen_at: null,
  agent_version: "", protocol_version: 0, certificate: null,
};

describe("node state (words, never colour alone)", () => {
  it("a node with a certificate and a fresh heartbeat is online", () => {
    expect(nodeState({ ...base, certificate: cert, online: true, last_seen_at: "2026-12-04T10:00:00Z" })).toBe("online");
  });
  it("a node seen before but silent now is offline, not unknown", () => {
    expect(nodeState({ ...base, certificate: cert, last_seen_at: "2026-12-04T10:00:00Z" })).toBe("offline");
  });
  it("an enrolled node that never reported is told apart from an offline one", () => {
    expect(nodeState({ ...base, certificate: cert })).toBe("silent");
  });
  it("a new node without a certificate waits for enrollment", () => {
    expect(nodeState(base)).toBe("awaiting");
  });
  it("a node that was seen but has no valid certificate now is not online, whatever the flag says", () => {
    expect(nodeState({ ...base, last_seen_at: "2026-12-04T10:00:00Z", online: true })).toBe("no_certificate");
  });
});
