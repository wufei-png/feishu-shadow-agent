import type { CommandResult } from "./types";

/** Build a display result for a failed request; the server may have received it. */
export function failedCommandResult(command: string, error: unknown, fallbackMessage: string): CommandResult {
  return {
    status: "failed",
    command,
    actor: "local_console",
    reason: null,
    target: {},
    changed: false,
    result: { error: error instanceof Error ? error.message : fallbackMessage },
    warnings: [],
    next_actions: []
  };
}
