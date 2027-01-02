import "./news.css";
import { useCallback } from "preact/hooks";
import type { Fleet } from "../../api";
import { usePoll } from "../../app/usePoll";
import { useText } from "../../i18n";
import { useNewsText } from "../../i18n/news";
import { Articles } from "./Articles";
import { getPulse } from "./api";
import { Direction } from "./Direction";
import { Flows } from "./Flows";
import { Mood } from "./Mood";
import { NewsBot } from "./NewsBot";
import { Quotes } from "./Quotes";
import { findIssues } from "./rules";
import { Events, Votes } from "./Votes";

interface Props {
  fleet: Fleet | null;
  /** The whole server is out of reach, which the page says already. */
  offline: boolean;
  theme: string;
}

/** What tonight's votes will be, then the evidence behind each of them. */
export function News({ fleet, offline, theme }: Props) {
  const text = useText();
  const say = useNewsText();
  const { data: pulse, failed } = usePoll(
    useCallback((signal: AbortSignal) => getPulse(text.lang, signal), [text.lang]),
    60_000,
  );
  const issues = pulse?.available ? findIssues(text, say, pulse, fleet) : [];
  return (
    <div class="view news">
      {issues.length > 0 && (
        <ul class="issues" aria-label={text.issues.label}>
          {issues.map(({ what, why }) => (
            <li key={what}>
              <b>{what}</b>
              {why && <span>{why}</span>}
            </li>
          ))}
        </ul>
      )}
      {failed && pulse && !offline && (
        <p class="warn" role="status">
          {say.stale}
        </p>
      )}
      {!pulse ? (
        <p class="empty">{failed ? say.failed : text.market.loading}</p>
      ) : !pulse.available ? (
        <p class="panel empty">{say.noSettings}</p>
      ) : (
        <>
          <section class="lead">
            <Direction bias={pulse.bias} />
            <div class="lead-plot">
              <Votes pulse={pulse} now={fleet?.now ?? ""} />
              <Events events={pulse.events} />
            </div>
          </section>
          <Mood pulse={pulse} theme={theme} />
        </>
      )}
      {/* Its own request: the list shows even when the rest cannot. */}
      <Articles />
      {pulse?.available && (
        <>
          <Quotes quotes={pulse.w2} />
          <Flows positions={pulse.w4} theme={theme} />
          <NewsBot bot={pulse.bot} />
        </>
      )}
    </div>
  );
}
