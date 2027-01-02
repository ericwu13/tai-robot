export const en = {
  title: "Bot monitor",
  language: "Language",
  theme: "Theme",
  dark: "Dark",
  light: "Light",
  views: {
    bots: "Bots",
    news: "News signals",
    workflows: "Workflows",
    loops: "Loops",
  },
  viewsLabel: "Views",
  market: {
    loading: "Loading…",
    degraded: "Session clock unavailable (holiday calendar error)",
    day: (closes: string) => `Day session · closes ${closes}`,
    night: (closes: string) => `Night session · closes ${closes}`,
    closed: "Market closed",
    closedUntil: (opens: string) => `Closed · opens ${opens}`,
  },
  ago: {
    seconds: (n: number) => `${n}s ago`,
    minutes: (n: number) => `${n}m ago`,
    hours: (n: number) => `${n}h ago`,
    days: (n: number) => `${n}d ago`,
  },
  updated: (time: string, ago: string) => `Updated ${time} (${ago})`,
  offline: "Can't reach the monitor. The figures on screen may be stale.",
  reconnected: "Connected again",
  versionsDiffer: "Versions differ",
  runtime: {
    dashboard: (version: string) => `Dashboard ${version}`,
    started: (at: string) => `started ${at}`,
    portfolio: (version: string) => `Portfolio ${version}`,
    api: (version: string) => `Capital API ${version}`,
  },
  notYet: {
    body: "This view has not moved here yet.",
    open: (name: string) => `See ${name} on the current dashboard`,
  },
};

export type Strings = typeof en;
