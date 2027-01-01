import { useLoopsText } from "../../i18n/loops";
import type { Critical, LoopsReply } from "./api";
import { Mark, TONES } from "./Mark";
import { type Choice, namesOf } from "./rules";

interface Props {
  data: LoopsReply;
  choice: Choice | null;
  onToggle: (choice: Choice, on: boolean) => void;
}

const works = ({ status }: Critical) => status === "partial" || status === "closed";

/** What costs real money when it goes wrong, by how well a loop corrects it. */
export function CriticalOutputs({ data, choice, onToggle }: Props) {
  const say = useLoopsText();
  const { critical } = data;
  const failing = critical.filter((c) => !works(c)).length;
  const names = namesOf(data.nodes);
  const loops = new Map(data.loops.map((loop) => [loop.id, loop]));
  const stops = (c: Critical) => {
    const { ring, blocks } = loops.get(c.loop)!;
    return say.stops(
      blocks.map((i) => `${names.get(ring[i]!)} → ${names.get(ring[(i + 1) % ring.length]!)}`),
    );
  };
  return (
    <section class="panel critical">
      <h2>
        <span>{say.outputs(critical.length)}</span>
        <wbr />
        <span>{failing ? say.failing(failing) : say.working}</span>
      </h2>
      <p class="notes">{say.rule}</p>
      {/* Worst first, as they come. */}
      {[...new Set(critical.map((c) => c.status))].map((status) => {
        const group = critical.filter((c) => c.status === status);
        return (
          <div key={status} class="group">
            <h3 class={TONES[status]}>{group[0]!.status_label}</h3>
            <ul>
              {group.map((c) => {
                const on = choice?.loop === c.loop && choice.node === c.node;
                return (
                  <li key={c.node}>
                    <button type="button" aria-pressed={on} onClick={() => onToggle({ loop: c.loop, node: c.node }, on)}>
                      <Mark status={c.status} />
                      <span>
                        <b>{names.get(c.node)}</b>
                        {c.gap && <span>{c.gap}</span>}
                        {!works(c) && <small>{stops(c)}</small>}
                      </span>
                    </button>
                  </li>
                );
              })}
            </ul>
          </div>
        );
      })}
    </section>
  );
}
