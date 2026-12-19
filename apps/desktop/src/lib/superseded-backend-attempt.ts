/** True when a backend dial lost to a newer connection attempt (for example an
 *  intentional backend recycle). The newer attempt owns the outcome, so the stale
 *  rejection must not surface as a boot failure. Matches the message after the
 *  IPC wrapper too: "Error invoking remote method 'hermes:connection': Error: …". */
export function isSupersededBackendAttempt(error: unknown): boolean {
  const message = error instanceof Error ? error.message : String(error ?? '')

  return message.includes('Hermes backend start was superseded by a newer connection attempt.')
}
