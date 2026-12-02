"""Fixed dashboard labels in zh and en.

Absent, empty, or any value other than ``en`` is zh, and the live zh path
keeps the sentence that was already in the caller (``pick``). ``en`` is
formatted from ``STRINGS``. The real-order token stays ``實單``; this table
does not accept another word for it.
"""

from __future__ import annotations

STRINGS: dict[str, dict[str, str]] = {
    "zh": {},
    "en": {},
}

_PAIRS = {
    "ctrl.unsupported": ("不支援的操作", "Unsupported action"),
    "ctrl.hung": ("機器人主程式卡住，不會讀取控制指令",
                  "The bot's main loop is stuck and will not read a control"),
    "ctrl.not_running": ("機器人目前沒有在執行", "The bot is not running"),
    "ctrl.gui": ("GUI 機器人，請在程式中操作", "This is a GUI bot; use the program window"),
    "ctrl.stop_pending": ("已送出停止指令，等待機器人停止中",
                          "A stop was already sent; waiting for the bot to stop"),
    "ctrl.switch_pending": ("已有模式切換請求處理中，請等待結果",
                            "A mode switch is already in progress"),
    "ctrl.switch_queued": ("已有模式切換等待套用", "A mode switch is already waiting to apply"),
    "ctrl.confirm_name": ("請輸入機器人名稱以確認停止", "Type the bot name to confirm the stop"),
    "ctrl.position_changed": ("持倉狀態已改變，請重新開啟停止視窗確認",
                              "The position changed; reopen the stop dialog and confirm"),
    "ctrl.auto_running_only": ("只有運作中的機器人才可切換實單",
                               "Only a running bot can switch to real orders"),
    "ctrl.auto_version": ("此機器人的版本不支援即時切換實單，請先更新機器人",
                          "This bot's version cannot switch to real orders live; update it first"),
    "ctrl.allow_live": ("設定 allow_live_override 為關閉，拒絕切換實單",
                        "allow_live_override is off; refusing the real-order switch"),
    "ctrl.not_opt_in": ("此機器人未在設定中允許切換實單",
                        "This bot is not allowed to switch to real orders"),
    "ctrl.need_ack": ("請輸入機器人名稱與「實單」以確認", "Type the bot name and 實單 to confirm"),
    "ctrl.loss_cap": ("請輸入有效的每日虧損上限（1–{cap} 新台幣）",
                      "Enter a daily loss limit from 1 to {cap} TWD"),
    "ctrl.already_auto": ("已經是實單模式", "Already in real-order mode"),
    "ctrl.sim_position": ("目前有模擬持倉，請等部位平倉後再切換",
                          "A simulated position is open; wait until it is flat"),
    "ctrl.need_confirm": ("缺少確認", "Confirmation missing"),
    "ctrl.already_paper": ("已經是模擬模式", "Already in sim mode"),
    "ctrl.position_blocks_paper": ("目前有持倉，機器人會拒絕切換；請等部位平倉後再試",
                                   "A position is open and the bot will refuse; wait until it is flat"),
    "ctrl.stop_sent": ("已送出停止指令；機器人會在數秒內停止（之後需重新部署才會再啟動）",
                       "Stop sent; the bot stops within a few seconds (deploy again to start it)"),
    "ctrl.auto_sent": ("已送出切換實單請求；機器人正在檢查帳戶持倉，結果會顯示在頁面上",
                       "Real-order switch sent; the bot is checking the account. The result shows on this page"),
    "ctrl.paper_live": ("已送出切換模擬指令；數秒內套用",
                        "Switch to sim sent; it applies within a few seconds"),
    "ctrl.paper_bar": ("已送出切換模擬指令；會在下一根策略 K 棒時套用",
                       "Switch to sim sent; it applies on the next strategy bar"),
    "ctrl.no_bot": ("找不到這個機器人", "No such bot"),
    "ctrl.write_failed": ("寫入控制檔失敗，請稍後再試",
                          "Could not write the control file; try again"),
    "wf.W1.name": ("行事曆", "Calendar"),
    "wf.W1.sched": ("每日 10:00", "Daily 10:00"),
    "wf.W1.desc": ("events.json：重大事件前暫停交易", "events.json: pause trading before major events"),
    "wf.W2.name": ("跨市場報價", "Cross-market quotes"),
    "wf.W2.sched": ("每 2 分鐘（08:00–05:00）", "Every 2 minutes (08:00-05:00)"),
    "wf.W2.desc": ("美股半導體／亞歐指數，達門檻寫 risk_off 與投票",
                   "US semiconductor and Asia-Europe indexes; threshold writes risk_off and a vote"),
    "wf.W3.name": ("RSS 新聞評分", "RSS news scoring"),
    "wf.W3.sched": ("每 30 分鐘", "Every 30 minutes"),
    "wf.W3.desc": ("Gemini 評分新聞，盤別累計達門檻投票",
                   "Gemini scores news; the session total votes at the threshold"),
    "wf.W4.name": ("籌碼（外資未平倉）", "Chips (foreign open interest)"),
    "wf.W4.sched": ("每日 04:15、16:15–22:15 每 2 小時",
                    "Daily 04:15, then every 2 hours 16:15-22:15"),
    "wf.W4.desc": ("TAIFEX 外資台指淨未平倉變化投票", "TAIFEX foreign TAIEX net-OI change vote"),
    "wf.W5.name": ("手動訊號", "Manual signal"),
    "wf.W5.sched": ("手動（Discord 連結）", "Manual (Discord link)"),
    "wf.W5.desc": ("手動寫入 risk_off / deploy / clear", "Manual risk_off / deploy / clear"),
    "wf.status.ok": ("正常", "OK"),
    "wf.status.warn": ("部分異常", "Partial fault"),
    "wf.status.stale": ("停滯", "Stale"),
    "wf.status.bad": ("失敗", "Failed"),
    "wf.status.off": ("未部署", "Not deployed"),
    "wf.status.unknown": ("狀態不明", "Unknown"),
    "wf.status.idle": ("閒置時段", "Idle hours"),
    "wf.upcoming": ("{n} 筆即將事件", "{n} upcoming events"),
    "wf.calendar_all_past": ("日曆 {n} 筆事件皆已過期（0 筆未來事件）",
                             "All {n} calendar events are in the past (0 upcoming)"),
    "wf.event_count": ("{n} 筆事件", "{n} events"),
    "wf.score_fail": ("連續 {n} 輪評分失敗：{err}", "{n} scoring runs failed in a row: {err}"),
    "wf.scored_n": ("評分 {n} 則", "scored {n}"),
    "wf.session_net": ("盤別累計 {net}", "session total {net}"),
    "wf.w1_fetch_fail": ("行事曆來源抓取失敗（連續 {n} 次）：{err}",
                         "Calendar fetch failed ({n} in a row): {err}"),
    "wf.w1_partial": ("部分行事曆來源失敗（沿用快取）：{names}",
                      "Some calendar sources failed (using cache): {names}"),
    "wf.w3_fetch_fail": ("所有新聞來源抓取失敗（連續 {n} 輪）：{err}",
                         "Every news source failed ({n} runs): {err}"),
    "wf.w3_partial": ("{failed}/{total} 個新聞來源抓取失敗{hosts}",
                      "{failed}/{total} news sources failed{hosts}"),
    "wf.w4_fetch_fail": ("TAIFEX／TWSE 抓取失敗（連續 {n} 次）：{err}",
                         "TAIFEX/TWSE fetch failed ({n} in a row): {err}"),
    "wf.w2_fetch": ("{failed}/{total} 個報價抓取失敗：{names}",
                    "{failed}/{total} quotes failed to fetch: {names}"),
    "wf.exit_code": ("結束代碼 {code}", "exit code {code}"),
    "wf.w1_note": ("未設定 news.events_path，讀取橋接目錄的 events.json",
                   "news.events_path is unset; reading events.json from the bridge directory"),
    "wf.w5_note": ("此主機沒有 n8n，手動訊號未部署；需要時在橋接主機執行 --force-fire",
                   "This host has no n8n, so the manual signal is not deployed; run --force-fire on the bridge host when needed"),
    "w2.tier.signal": ("訊號層", "Signal tier"),
    "w2.tier.signal_hint": ("下跌且達票數門檻可觸發 risk_off",
                            "A down move that meets the vote count can fire risk_off"),
    "w2.tier.alert": ("警示層", "Alert tier"),
    "w2.tier.alert_hint": ("只通知、計入票數，不會單獨觸發訊號",
                           "Notify and count only; cannot fire a signal alone"),
    "w2.fired.signal-down": ("訊號層下跌（risk_off）", "Signal tier down (risk_off)"),
    "w2.fired.signal-down(no-quorum)": ("訊號層下跌（未達票數，只通知）",
                                        "Signal tier down (below the vote count, notify only)"),
    "w2.fired.signal-up": ("訊號層上漲（只通知）", "Signal tier up (notify only)"),
    "w2.fired.alert-down": ("警示層下跌", "Alert tier down"),
    "w2.fired.alert-up": ("警示層上漲", "Alert tier up"),
    "w2.stale.fetch": ("抓取失敗", "Fetch failed"),
    "w2.stale.old": ("報價過舊", "Quote is stale"),
    "w2.stale.closed": ("非交易時段", "Outside trading hours"),
    "w4.up": ("偏多投票", "Bullish vote"),
    "w4.down": ("偏空投票", "Bearish vote"),
    "w4.no_vote": ("不投票", "No vote"),
    "w4.reason.hysteresis": ("ΔOI 未達 1,000 口，訊號太弱，不投票",
                             "Delta OI is under 1,000 contracts, too weak to vote"),
    "w4.reason.contradiction": ("期貨與現貨方向相反（多半是避險），不投票",
                                "Futures and cash disagree (usually a hedge); no vote"),
    "w4.reason.strong": ("ΔOI 達 5,000 口以上，強訊號",
                         "Delta OI is 5,000 contracts or more, a strong signal"),
    "w4.reason.agrees": ("ΔOI 偏弱，但外資現貨買賣超同向確認",
                         "Delta OI is weak, but foreign cash flow confirms it"),
    "w4.reason.no_equity": ("ΔOI 偏弱且現貨沒有同向確認，不投票",
                            "Delta OI is weak and cash flow does not confirm; no vote"),
    "w4.reason.no_history": ("缺少前一交易日未平倉，僅記錄今日水位",
                             "No previous session open interest; this session's level only"),
    "w4.reason.twse_down": ("證交所現貨資料暫時取不到，無法排除避險，不投票（稍後重試）",
                            "TWSE cash data is unavailable, so a hedge cannot be ruled out; no vote (retry later)"),
    "w4.reason.backfill": ("回補資料：W4 當時尚未記錄，沒有實際決策",
                           "Backfill: W4 had not recorded a decision then"),
    "w4.reason.twse_empty": ("證交所現貨資料尚無內容，不投票（稍後重試）",
                             "TWSE cash data is empty; no vote (retry later)"),
    "sym.SOXX": ("費半 ETF", "SOX ETF"),
    "sym.TSM": ("台積電 ADR", "TSMC ADR"),
    "sym.QQQ": ("那斯達克 100", "Nasdaq 100"),
    "sym.ASML.AS": ("艾司摩爾", "ASML"),
    "sym.^STOXX50E": ("歐洲 50", "Euro Stoxx 50"),
    "sym.NQ=F": ("那指期貨", "Nasdaq futures"),
    "sym.^N225": ("日經 225", "Nikkei 225"),
    "sym.^KS11": ("韓國綜合", "KOSPI"),
    "sym.^HSI": ("恆生指數", "Hang Seng"),
    "sym.^TWII": ("台灣加權", "TAIEX"),
    "sym.000001.SS": ("上證指數", "Shanghai Composite"),
    "vote.W2": ("W2 跨市場", "W2 cross-market"),
    "vote.W3": ("W3 RSS 新聞", "W3 RSS news"),
    "vote.W4": ("W4 籌碼", "W4 chips"),
    "vote.too_old": ("分類時已超過 {limit} 小時（{age} 小時），將不計入",
                     "Past the {limit} h limit ({age} h at classification); it will not count"),
    "pulse.calendar_past": ("日曆 {n} 筆事件皆已過期", "All {n} calendar events are in the past"),
}

for _key, (_zh, _en) in _PAIRS.items():
    STRINGS["zh"][_key] = _zh
    STRINGS["en"][_key] = _en


def lang_code(value) -> str:
    """``en`` only when the value is that word. Everything else is zh."""
    return "en" if str(value or "").strip().lower() == "en" else "zh"


def T(lang, key: str, **kw) -> str:
    text = STRINGS[lang_code(lang)][key]
    return text.format(**kw) if kw else text


def pick(lang, key: str, zh: str, **kw) -> str:
    """Return ``zh`` unchanged, or the English sentence for ``key``.

    Callers pass the sentence the zh page already shows, so a default
    request stays byte-identical. ``kw`` formats the English template only.
    """
    if lang_code(lang) != "en":
        return zh
    return T("en", key, **kw)
