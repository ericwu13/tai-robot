export const en = {
  stale: "The latest reply failed. This is the one before.",
  failed: "The workflows could not be read. Trying again every 30 seconds.",
  noSettings:
    "news settings not found (the news section of settings.yaml), so the bridge directory cannot be located",
  allStale:
    "Every bridge feed is stale: this machine's bridge directory may be frozen and the schedule is running on another host. Open the dashboard on the bridge host.",
  machine: (host: string) => `This machine ${host}`,
  data: {
    tip: "Host that writes runs/*.jsonl",
    same: "Data host = this machine",
    foreign: (hosts: string[]) => `Data host: ${hosts.join(", ")} (not this machine)`,
    unknown: "Data host: not recorded",
    unknownTip: "The older bridge does not record the host",
  },
  status: "Status",
  name: "Workflow",
  schedule: "Schedule",
  last: "Last run",
  next: "Next",
  day: "24 hours",
  dayTip: "Runs in the last 24 hours (failures)",
  fails: (n: number) => ` (failed ${n})`,
  noRunsTip: "The older bridge does not record each run",
  result: "Last result",
  host: "Host",
  due: {
    soon: (at: string) => `${at} (due)`,
    minutes: (at: string, n: number) => `${at} (in ${n} min)`,
    hours: (at: string, n: number) => `${at} (in ${n} h)`,
    tomorrow: (at: string) => `${at} (tomorrow)`,
  },
  note: "Source: the bridge directory's runs/<W>.jsonl (a current bridge records every run); otherwise each bridge's own state file. Stale = a missed schedule; W2 runs only from 08:00 to 05:00. Display only; it does not affect votes.",
};

export type WorkflowsStrings = typeof en;
