// What the UI says about a node (MIM-UX-001): every state has its own word.
// The source is the panel's record of the agent's signals on the control
// endpoint: "online" means a signal within the panel's online window.
import { type Node } from "./api";

export type NodeState = "online" | "offline" | "silent" | "awaiting" | "no_certificate";

export function nodeState(n: Node): NodeState {
  if (!n.certificate) {
    // Without a valid certificate the node cannot reach the control
    // endpoint, whatever an earlier signal says.
    return n.last_seen_at ? "no_certificate" : "awaiting";
  }
  if (!n.last_seen_at) {
    return "silent";
  }
  return n.online ? "online" : "offline";
}

export const nodeStates: NodeState[] = ["online", "offline", "silent", "awaiting", "no_certificate"];
