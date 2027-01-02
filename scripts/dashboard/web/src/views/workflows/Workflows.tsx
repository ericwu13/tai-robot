import "./workflows.css";
import { useCallback } from "preact/hooks";
import { ago, int, shortTime } from "../../app/format";
import { usePoll } from "../../app/usePoll";
import { useText } from "../../i18n";
import { useWorkflowsText } from "../../i18n/workflows";
import { getWorkflows, type Workflow, type WorkflowStatus } from "./api";
import { nextDue } from "./rules";

const TONES: Partial<Record<WorkflowStatus, string>> = { ok: "ok", warn: "warn", stale: "warn", bad: "bad" };

/** Did each bridge run, when, did it work, and on which machine. */
export function Workflows({ offline }: { offline: boolean }) {
  const text = useText();
  const say = useWorkflowsText();
  const { data, failed } = usePoll(
    useCallback((signal: AbortSignal) => getWorkflows(text.lang, signal), [text.lang]),
    30_000,
  );
  if (!data) return <p class="empty">{failed ? say.failed : text.market.loading}</p>;
  if (!data.available) return <p class="panel empty">{say.noSettings}</p>;
  const { data_hosts: hosts, foreign_host: foreign } = data;
  return (
    <div class="view workflows">
      {failed && !offline && (
        <p class="warn" role="status">
          {say.stale}
        </p>
      )}
      {data.all_stale && (
        <p class="banner" role="alert">
          {say.allStale}
        </p>
      )}
      <section class="panel">
        <div class="toolbar">
          <h2>{text.views.workflows}</h2>
          <p class="notes">
            <span>{say.machine(data.host || "—")}</span>
            {hosts.length ? (
              <span class={foreign ? "warn" : ""} title={say.data.tip}>
                {foreign ? say.data.foreign(hosts) : say.data.same}
              </span>
            ) : (
              <span title={say.data.unknownTip}>{say.data.unknown}</span>
            )}
          </p>
        </div>
        <table>
          <thead>
            <tr>
              <th>{say.status}</th>
              <th>{say.name}</th>
              <th>{say.schedule}</th>
              <th>{say.last}</th>
              <th>{say.next}</th>
              <th class="num" title={say.dayTip}>
                {say.day}
              </th>
              <th>{say.result}</th>
              <th>{say.host}</th>
            </tr>
          </thead>
          <tbody>
            {data.rows.map((row) => (
              <Row key={row.id} row={row} now={data.now} />
            ))}
          </tbody>
        </table>
        <p class="notes pad">{say.note}</p>
      </section>
    </div>
  );
}

function Row({ row, now }: { row: Workflow; now: string }) {
  const text = useText();
  const say = useWorkflowsText();
  const { last_run: last, error, warning, result, note } = row;
  return (
    <tr>
      <td class="state">
        <span class="chip" data-tone={TONES[row.status] ?? "off"}>
          {row.status_label}
        </span>
      </td>
      <th scope="row">
        {row.id} {row.name}
        <small>{row.desc}</small>
      </th>
      <td class="schedule" data-label={say.schedule}>
        {row.schedule}
      </td>
      <td data-label={say.last} title={last ?? undefined}>
        {last ? (
          <>
            {ago(text, row.age_s)}
            <small>{shortTime(last)}</small>
          </>
        ) : (
          "—"
        )}
      </td>
      <td data-label={say.next}>{nextDue(say, row.next_due, now)}</td>
      <td class="num" data-label={say.day}>
        {row.source === "runs" ? (
          <>
            {int(row.runs_24h)}
            {row.fails_24h > 0 && <span class="bad">{say.fails(row.fails_24h)}</span>}
          </>
        ) : (
          <span class="soft" title={say.noRunsTip}>
            —
          </span>
        )}
      </td>
      <td class="result wide" data-label={say.result}>
        {error && <p class="bad">{error}</p>}
        {warning && <p class="warn">{warning}</p>}
        {result && <p>{result}</p>}
        {note && <p class="soft">{note}</p>}
        {!(error || warning || result || note) && "—"}
      </td>
      <td data-label={say.host}>{row.host || <span class="soft">—</span>}</td>
    </tr>
  );
}
