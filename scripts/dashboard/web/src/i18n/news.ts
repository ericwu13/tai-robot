import { useText } from ".";
import { en, type NewsStrings } from "./news.en";
import { zh } from "./news.zh";

export type { NewsStrings };
export const newsTexts = { en, zh };

export const useNewsText = () => newsTexts[useText().lang];
