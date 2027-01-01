import type { WorkflowsStrings } from "./workflows.en";

export const zh: WorkflowsStrings = {
  stale: "最近一次讀取失敗，這裡是上一次的資料。",
  failed: "工作流程讀取失敗，每 30 秒會再試一次。",
  noSettings: "找不到 news 設定（settings.yaml 的 news 區段），無法定位橋接目錄",
  allStale:
    "所有橋接資料都已停滯：這台主機的橋接目錄可能已凍結，排程在另一台主機執行。請改看橋接主機上的儀表板。",
  machine: (host) => `本機 ${host}`,
  data: {
    tip: "寫入 runs/*.jsonl 的主機",
    same: "資料主機＝本機",
    foreign: (hosts) => `資料主機：${hosts.join("、")}（不是本機）`,
    unknown: "資料主機：未記錄",
    unknownTip: "舊版橋接不記錄主機",
  },
  status: "狀態",
  name: "工作流程",
  schedule: "排程",
  last: "最後執行",
  next: "下次",
  day: "24 小時",
  dayTip: "近 24 小時的執行次數（失敗次數）",
  fails: (n) => `（失敗 ${n}）`,
  noRunsTip: "舊版橋接不記錄每次執行",
  result: "最後結果",
  host: "主機",
  due: {
    soon: (at) => `${at}（即將）`,
    minutes: (at, n) => `${at}（${n} 分後）`,
    hours: (at, n) => `${at}（${n} 小時後）`,
    tomorrow: (at) => `${at}（明天）`,
  },
  note: "資料來源：橋接目錄的 runs/<W>.jsonl（新版橋接每次執行都會記錄），沒有時改讀各橋接自己的狀態檔。 停滯＝錯過排程；W2 只在 08:00–05:00 執行。僅供顯示，不影響投票。",
};
