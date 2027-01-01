import { getJson } from "../../api";

export type LoopStatus = "broken" | "off" | "partial" | "closed";
export type StepState = "ok" | "partial" | "human" | "off" | "missing";

export interface LoopNode {
  id: string;
  label: string;
  /** Its place on the map's grid. */
  col: number;
  row: number;
  kind: "input" | "data" | "human" | "missing";
  age_s: number | null;
}

export interface Edge {
  from: string;
  to: string;
  state: StepState;
  state_label: string;
  /** `path/to/module.py::symbol`. */
  code: string[];
  note: string;
  /** The setting it hangs on; null where portfolio.yaml cannot be read. */
  switch: { key: string; value: boolean | null } | null;
  /** Grid points on its way; none for a straight line. */
  route: [number, number][];
}

export interface Loop {
  id: string;
  name: string;
  desc: string;
  gap: string;
  /** Its nodes in order; the last one leads back to the first. */
  ring: string[];
  status: LoopStatus;
  status_label: string;
  switch_unread: boolean;
  /** The steps of the ring that stop it. */
  blocks: number[];
}

/** An output that costs real money when it is wrong, and the loop that corrects it. */
export interface Critical {
  node: string;
  loop: string;
  status: LoopStatus;
  status_label: string;
  gap: string;
}

/** Worst first, as the server sorts them. */
export interface LoopsReply {
  nodes: LoopNode[];
  edges: Edge[];
  loops: Loop[];
  critical: Critical[];
  records: { name: string; desc: string }[];
}

/** The server words the map, so it is told the language. */
export const getLoops = (lang: string, signal: AbortSignal) =>
  getJson<LoopsReply>(`/api/loops?lang=${lang}`, signal);
