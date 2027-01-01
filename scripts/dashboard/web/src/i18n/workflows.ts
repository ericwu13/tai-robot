import { useText } from ".";
import { en } from "./workflows.en";
import { zh } from "./workflows.zh";

export const workflowsTexts = { en, zh };

export const useWorkflowsText = () => workflowsTexts[useText().lang];
