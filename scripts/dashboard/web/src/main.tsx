import { render } from "preact";
import { App } from "./app/App";
import "./styles/tokens.css";
import "./styles/app.css";
import "./styles/overview.css";
import "./styles/panels.css";

render(<App />, document.getElementById("app")!);
