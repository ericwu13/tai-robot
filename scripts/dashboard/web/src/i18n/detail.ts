import { useText } from ".";
import { type DetailStrings, en } from "./detail.en";
import { zh } from "./detail.zh";

export type { DetailStrings };
export const detailTexts = { en, zh };

export const useDetailText = () => detailTexts[useText().lang];
