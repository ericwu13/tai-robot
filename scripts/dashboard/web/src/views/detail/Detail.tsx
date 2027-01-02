import "./detail.css";
import { useCallback, useState } from "preact/hooks";
import { type Fleet, getBot } from "../../api";
import { viewHash } from "../../app/route";
import { type Poll, usePoll } from "../../app/usePoll";
import type { Answer } from "../../control/send";
import { useText } from "../../i18n";
import { useDetailText } from "../../i18n/detail";
import { Candles } from "./Candles";
import { Figures } from "./Figures";
import { Head } from "./Head";
import { Pnl } from "./Pnl";
import { Records, type Tab } from "./Records";
import { RegimeNow } from "./Regime";

export interface DetailProps {
  /** One bot for as long as this is mounted. */
  id: string;
  fleet: Poll<Fleet>;
  theme: string;
  onSay: (answer: Answer) => void;
}

/** A trading day chosen in the P&L chart. */
export interface Picked {
  /** The night it opened with, which its trades are filed under. */
  night: string;
  day: string;
  /** Trades closed in it, whether or not the list still holds them. */
  traded: boolean;
}

export function Detail({ id, fleet, theme, onSay }: DetailProps) {
  const { lang, market } = useText();
  const say = useDetailText();
  const poll = usePoll(
    useCallback((signal: AbortSignal) => getBot(id, lang, signal), [id, lang]),
    10_000,
  );
  const [tab, setTab] = useState<Tab>("trades");
  const [picked, setPicked] = useState<Picked | null>(null);
  const detail = poll.data;
  const known = !fleet.data || fleet.data.bots.some((bot) => bot.id === id);
  return (
    <div class="view detail">
      <a class="back" href={viewHash("bots")}>
        {say.back}
      </a>
      {!detail ? (
        <p class="empty">
          {!poll.failed ? market.loading : known ? say.unreadable : say.unknown(id)}
        </p>
      ) : (
        <>
          <Head
            bot={detail.bot}
            fleet={fleet.data}
            onAnswer={(answer) => {
              onSay(answer);
              fleet.refresh();
              poll.refresh();
            }}
          />
          {poll.failed && !fleet.failed && (
            <p class="warn" role="status">
              {say.stale}
            </p>
          )}
          <Figures bot={detail.bot} fleet={fleet.data} />
          <div class="beside" data-rail={!!detail.regime}>
            <Candles bot={detail.bot} band={detail.regime?.band ?? null} theme={theme} />
            {detail.regime && <RegimeNow regime={detail.regime} />}
          </div>
          <Pnl
            bot={detail.bot}
            equity={detail.equity}
            now={fleet.data?.now ?? ""}
            theme={theme}
            picked={picked?.night ?? null}
            onPick={(day) => {
              setPicked(day);
              if (day) setTab("trades");
            }}
          />
          <Records
            detail={detail}
            fleet={fleet.data}
            tab={tab}
            onTab={setTab}
            picked={picked}
            onClear={() => setPicked(null)}
          />
        </>
      )}
    </div>
  );
}
