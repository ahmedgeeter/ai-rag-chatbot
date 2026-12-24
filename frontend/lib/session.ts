let sessionId: string | undefined;

/** Random id for this page load. The backend keeps one PDF index per id. */
export const getSessionId = () => (sessionId ??= crypto.randomUUID());
