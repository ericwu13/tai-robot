import type { Strings } from "./en";

export const zh: Strings = {
  title: "機器人監控",
  language: "語言",
  theme: "主題",
  dark: "深色",
  light: "淺色",
  views: {
    bots: "機器人",
    news: "新聞訊號",
    workflows: "工作流程",
    loops: "迴圈",
  },
  viewsLabel: "畫面",
  market: {
    loading: "讀取中…",
    degraded: "休市判斷不可用（假日曆異常）",
    day: (closes) => `日盤交易中・${closes} 收盤`,
    night: (closes) => `夜盤交易中・${closes} 收盤`,
    closed: "休市中",
    closedUntil: (opens) => `休市中・${opens} 開盤`,
  },
  ago: {
    seconds: (n) => `${n} 秒前`,
    minutes: (n) => `${n} 分鐘前`,
    hours: (n) => `${n} 小時前`,
    days: (n) => `${n} 天前`,
  },
  updated: (time, ago) => `資料更新：${time}（${ago}）`,
  offline: "無法連線到監控伺服器，畫面上的資料可能已過時。",
  reconnected: "已重新連線",
  versionsDiffer: "版本不一致",
  runtime: {
    dashboard: (version) => `儀表板 ${version}`,
    started: (at) => `${at} 啟動`,
    portfolio: (version) => `投組 ${version}`,
    api: (version) => `群益API ${version}`,
  },
  notYet: {
    body: "這個畫面還沒搬過來。",
    open: (name) => `到現有的 dashboard 看${name}`,
  },
};
