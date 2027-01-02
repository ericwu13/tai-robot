import { useLayoutEffect, useRef, useState } from "preact/hooks";
import type { Bot, Fleet } from "../api";
import { lots } from "../app/format";
import { useText } from "../i18n";
import { useDetailText } from "../i18n/detail";
import { type Action, buttons, canControl, isConfirmed, requestFor, type Typed } from "./rules";
import { type Answer, sendControl } from "./send";

interface Props {
  bot: Bot;
  fleet: Fleet;
  /** The server answered, or could not be reached. */
  onAnswer: (answer: Answer) => void;
}

/** Stop and mode switches, shown only where the server takes them. */
export function Controls({ bot, fleet, onAnswer }: Props) {
  const { lang } = useText();
  const { control: say, toast } = useDetailText();
  // The bot as it was when its dialog opened: a later poll must not change what
  // is being confirmed.
  const [asking, setAsking] = useState<{ action: Action; bot: Bot } | null>(null);
  return (
    <>
      {canControl(fleet, bot) && (
        <div class="controls">
          {!bot.headless && <small>{say.gui}</small>}
          {buttons(bot).map(({ action, disabled }) => (
            <button
              key={action}
              type="button"
              class={action === "paper" ? "primary" : "danger"}
              disabled={disabled}
              onClick={() => setAsking({ action, bot })}
            >
              {say[action]}
            </button>
          ))}
        </div>
      )}
      {asking && (
        <Confirm
          {...asking}
          onClose={async (typed) => {
            setAsking(null);
            if (typed)
              onAnswer(await sendControl(requestFor(asking.action, asking.bot, typed), lang, toast));
          }}
        />
      )}
    </>
  );
}

interface ConfirmProps {
  action: Action;
  bot: Bot;
  /** With what was typed, or null when it was called off. */
  onClose: (typed: Typed | null) => void;
}

function typedIn(form: HTMLFormElement): Typed {
  const value = (name: string) =>
    form.querySelector<HTMLInputElement>(`[name="${name}"]`)?.value.trim() ?? "";
  return { name: value("name"), ack: value("ack"), limit: value("limit") };
}

function Confirm({ action, bot, onClose }: ConfirmProps) {
  const text = useText();
  const { control, dialog: say } = useDetailText();
  const box = useRef<HTMLDialogElement>(null);
  const form = useRef<HTMLFormElement>(null);
  const [ready, setReady] = useState(action === "paper");
  useLayoutEffect(() => box.current!.showModal(), []);
  const { position } = bot;
  const field = (name: keyof Typed, label: string, placeholder: string, more = {}) => (
    <label>
      {label}
      <input name={name} autocomplete="off" placeholder={placeholder} {...more} />
    </label>
  );
  return (
    <dialog
      ref={box}
      aria-labelledby="confirm-title"
      onClose={() => {
        const typed = typedIn(form.current!);
        const agreed = box.current!.returnValue === "ok" && isConfirmed(action, bot, typed);
        onClose(agreed ? typed : null);
      }}
    >
      <form
        ref={form}
        method="dialog"
        onInput={(e) => setReady(isConfirmed(action, bot, typedIn(e.currentTarget)))}
      >
        <h3 id="confirm-title">{say.title[action](bot.bot_name)}</h3>
        {action === "stop" && (
          <>
            <p>{say.stop}</p>
            {/* A bot whose mode is unknown may be a real one. */}
            {bot.trading_mode !== "paper" && position && (
              <p class="bad">
                {say.stopReal(text.sides[position.side] ?? position.side, position.size)}
              </p>
            )}
            {bot.session_stale && (
              <p class="bad">
                {say.stale(
                  lots(text, position ? (position.side === "LONG" ? 1 : -1) * position.size : 0),
                )}
              </p>
            )}
            {field("name", say.typeName, bot.bot_name)}
          </>
        )}
        {action === "auto" && (
          <>
            <p class="bad">{say.auto}</p>
            <p>{say.autoChecks}</p>
            <p class="soft">{say.autoRestart}</p>
            {field("limit", say.lossLimit, say.lossLimitHint, {
              type: "number",
              min: "1",
              step: "1",
              inputmode: "numeric",
            })}
            {field("name", say.typeNameToo, bot.bot_name)}
            {field("ack", say.typeAck, say.ackHint)}
          </>
        )}
        {action === "paper" && (
          <>
            <p>
              {say.paper}
              {bot.supports_mode_request
                ? say.paperSoon
                : say.paperNextBar(bot.interval_s ? bot.interval_s / 60 : 0)}
            </p>
            <p>{say.paperRefused}</p>
            <p class="soft">{say.paperRestart}</p>
          </>
        )}
        <div class="choices">
          <button value="cancel" formnovalidate>
            {say.cancel}
          </button>
          <button value="ok" class={action === "paper" ? "primary" : "danger"} disabled={!ready}>
            {action === "stop" ? say.stopNow : control[action]}
          </button>
        </div>
      </form>
    </dialog>
  );
}
