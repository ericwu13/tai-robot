import { ago } from "../../app/format";
import { reducedMotion } from "../../components/motion";
import { useText } from "../../i18n";
import { useLoopsText } from "../../i18n/loops";
import type { Loop, LoopsReply, StepState } from "./api";
import { LoopChip, Mark } from "./Mark";
import { type Choice, edgeKey, inLoop, type Layout, namesOf, stepsOf } from "./rules";

const TONES: Record<StepState, string> = { ok: "ok", partial: "warn", human: "warn", off: "off", missing: "bad" };

interface Props {
  data: LoopsReply;
  layout: Layout;
  loop: Loop | null;
  choice: Choice;
  still: boolean;
  onStill: (still: boolean) => void;
  onChoose: (choice: Choice | null) => void;
}

/** What is chosen, in one line, and how to stop it or take it back. */
export function Bar({ data, layout, loop, choice, still, onStill, onChoose }: Props) {
  const say = useLoopsText();
  const at = stepName(data, choice);
  const others = data.loops.filter((other) => other !== loop && inLoop(other, choice));
  const how = loop
    ? flowOf(loop, layout, say.flow)
    : others.length
      ? say.shared(others.length)
      : say.nowhere;
  const title = loop ? loop.name : at;
  return (
    <section class="panel bar">
      <h2>{title}</h2>
      <p>{how}</p>
      {loop && <LoopChip status={loop.status} label={loop.status_label} />}
      <span class="acts">
        {loop && !reducedMotion() && (
          <Act name={still ? say.play : say.pause} onClick={() => onStill(!still)}>
            <path d={still ? "M4 2.5v7L10 6z" : "M3 2.5h2v7H3zM7 2.5h2v7H7z"} />
          </Act>
        )}
        <Act name={say.close} onClick={() => onChoose(null)}>
          <path class="open" d="M3 3l6 6M9 3L3 9" />
        </Act>
      </span>
      {others.length > 0 && (
        <p class="also">
          {loop && <span>{say.also(at)}</span>}
          {others.map((other) => (
            <button
              key={other.id}
              type="button"
              title={other.status_label}
              onClick={() => onChoose({ loop: other.id })}
            >
              <Mark status={other.status} />
              {other.name}
            </button>
          ))}
        </p>
      )}
      {/* Said once: a refresh that changes nothing writes nothing here. */}
      <p class="sr" role="status">{`${title} ${how}`}</p>
    </section>
  );
}

function Act({ name, onClick, children }: { name: string; onClick: () => void; children: preact.ComponentChildren }) {
  return (
    <button type="button" aria-label={name} title={name} onClick={onClick}>
      <svg viewBox="0 0 12 12" aria-hidden="true">
        {children}
      </svg>
    </button>
  );
}

function stepName({ nodes }: LoopsReply, { node, edge }: Choice): string {
  const names = namesOf(nodes);
  return (edge ? edge.split(">") : node ? [node] : []).map((id) => names.get(id)).join(" → ");
}

/** Whether the loop gets round, in a few words. */
function flowOf(loop: Loop, { lines }: Layout, say: ReturnType<typeof useLoopsText>["flow"]): string {
  if (loop.blocks.length) return say.stops(loop.blocks[0]! + 1);
  const states = stepsOf(loop).map((key) => lines.get(key)!.state);
  const waits = states.filter((state) => state === "human" || state === "partial").length;
  return waits ? say.waits(states.length, waits) : say.ok(states.length);
}

/** What the loop is for, why it is not closed, and the code behind every step. */
export function Detail({ data, layout, loop, choice }: Pick<Props, "data" | "layout" | "choice"> & { loop: Loop }) {
  const text = useText();
  const say = useLoopsText();
  const nodes = new Map(data.nodes.map((n) => [n.id, n]));
  return (
    <section class="panel steps">
      <div class="prose pad">
        <p>{loop.desc}</p>
        {loop.gap && (
          <p class={loop.status === "broken" ? "bad" : ""}>
            <b>{loop.status === "broken" ? say.gap : say.note}</b> {loop.gap}
          </p>
        )}
        {loop.switch_unread && <p class="notes">{say.unread}</p>}
      </div>
      <table>
        <thead>
          <tr>
            <th>{say.step}</th>
            <th>{say.status}</th>
            <th>{say.code}</th>
            <th>{say.age}</th>
          </tr>
        </thead>
        <tbody>
          {stepsOf(loop).map((key, i) => {
            const line = layout.lines.get(key)!;
            const from = nodes.get(line.from)!;
            const marked = choice.node ? choice.node === from.id : choice.edge === edgeKey(line.from, line.to);
            return (
              <tr key={key} data-on={marked || undefined}>
                <th scope="row">{`${i + 1}. ${from.label} → ${nodes.get(line.to)!.label}`}</th>
                <td class="state">
                  <span class="chip" data-tone={TONES[line.state]}>
                    {line.state_label}
                  </span>
                </td>
                <td class="wide">
                  {line.note && <p>{line.note}</p>}
                  {line.switch && <p>{say.setting(line.switch.key, !!line.switch.value)}</p>}
                  {line.code.map((code) => (
                    <code key={code}>{code}</code>
                  ))}
                </td>
                <td class="soft" data-label={say.age}>
                  {ago(text, from.age_s)}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </section>
  );
}
