import { createContext } from "preact";
import { useContext } from "preact/hooks";
import { en, type Strings } from "./en";
import { zh } from "./zh";

export type { Strings };
export const texts = { en, zh };

export const Text = createContext<Strings>(en);
export const useText = () => useContext(Text);
