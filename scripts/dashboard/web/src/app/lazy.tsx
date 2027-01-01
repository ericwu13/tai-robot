import type { ComponentType } from "preact";
import { useEffect, useState } from "preact/hooks";
import { useText } from "../i18n";

/** A view in a file of its own, loaded with the first look at it. */
export function lazy<Props extends object>(load: () => Promise<ComponentType<Props>>) {
  let view: ComponentType<Props> | undefined;
  return function Lazy(props: Props) {
    const text = useText();
    const [, setReady] = useState(!!view);
    const [failed, setFailed] = useState(false);
    useEffect(() => {
      if (view) return;
      let gone = false;
      load().then(
        (loaded) => {
          view = loaded;
          if (!gone) setReady(true);
        },
        () => gone || setFailed(true),
      );
      return () => {
        gone = true;
      };
    }, []);
    const Loaded = view;
    if (Loaded) return <Loaded {...props} />;
    if (!failed) return <p class="empty">{text.market.loading}</p>;
    // A tab left open across an update asks for a file that is gone.
    return (
      <p class="empty" role="alert">
        {text.outdated.body}{" "}
        <button type="button" onClick={() => location.reload()}>
          {text.outdated.reload}
        </button>
      </p>
    );
  };
}
