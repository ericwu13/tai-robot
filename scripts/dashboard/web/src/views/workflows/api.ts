import { getJson } from "../../api";

export type WorkflowStatus = "ok" | "warn" | "stale" | "bad" | "off" | "unknown" | "idle";

export interface Workflow {
  /** W1 to W5. */
  id: string;
  name: string;
  schedule: string;
  desc: string;
  last_run: string | null;
  age_s: number | null;
  next_due: string | null;
  result: string;
  error: string;
  warning: string;
  note: string;
  host: string;
  runs_24h: number;
  fails_24h: number;
  /** "runs": it logs every run, so the last day's can be counted. */
  source: "runs" | "state" | "none";
  status: WorkflowStatus;
  status_label: string;
}

export type WorkflowsReply =
  | { available: false }
  | {
      available: true;
      now: string;
      host: string;
      /** The machines that wrote the run logs. */
      data_hosts: string[];
      foreign_host: boolean;
      all_stale: boolean;
      rows: Workflow[];
    };

/** The server words most of it, so it is told the language. */
export const getWorkflows = (lang: string, signal: AbortSignal) =>
  getJson<WorkflowsReply>(`/api/workflows?lang=${lang}`, signal);
