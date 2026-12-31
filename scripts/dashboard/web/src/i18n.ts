export type Lang = "en" | "zh";

/** The choice made on the current page: same storage key, same default. */
export function readLang(): Lang {
  try {
    if (localStorage.getItem("dashboardLang") === "zh") return "zh";
  } catch {
    /* private mode */
  }
  return "en";
}

export const strings = {
  en: {
    title: "Bot monitor",
    status: "The new dashboard is being built here.",
    detail: "Bots, charts and controls are all on the current dashboard.",
    open: "Open the current dashboard",
    version: "Server version",
    loading: "Checking the server",
    offline: "The dashboard server did not answer. Reload to try again.",
  },
  zh: {
    title: "機器人監控",
    status: "新版 dashboard 正在這裡搭建。",
    detail: "機器人、圖表和控制功能都在現有的 dashboard。",
    open: "開啟現有的 dashboard",
    version: "伺服器版本",
    loading: "正在確認伺服器",
    offline: "dashboard 伺服器沒有回應，請重新整理再試。",
  },
} as const;
