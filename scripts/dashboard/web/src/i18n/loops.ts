import { useText } from ".";
import { en } from "./loops.en";
import { zh } from "./loops.zh";

export const loopsTexts = { en, zh };

export const useLoopsText = () => loopsTexts[useText().lang];
