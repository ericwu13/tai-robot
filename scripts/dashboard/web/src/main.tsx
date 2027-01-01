import { render } from "preact";
import { App } from "./app/App";
import { readLang } from "./i18n";
import "./styles/tokens.css";
import "./styles/app.css";

const lang = readLang();
document.documentElement.lang = lang === "zh" ? "zh-Hant" : "en";
render(<App lang={lang} />, document.getElementById("app")!);
