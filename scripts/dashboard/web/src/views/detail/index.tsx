import { useEffect, useState } from "preact/hooks";
import { useText } from "../../i18n";
import type { Detail as Page, DetailProps } from "./Detail";

let page: typeof Page | undefined;

/** The bot page, loaded with the first look at a bot. */
export function Detail(props: DetailProps) {
  const text = useText();
  const [, setReady] = useState(!!page);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (page) return;
    let gone = false;
    import("./Detail").then(
      ({ Detail }) => {
        page = Detail;
        if (!gone) setReady(true);
      },
      () => gone || setFailed(true),
    );
    return () => {
      gone = true;
    };
  }, []);
  const Loaded = page;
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
}
