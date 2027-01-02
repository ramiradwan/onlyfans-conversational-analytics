/** What follows a failure: the app asks again by itself, this account doesn't have it,
 * or the same request would be refused again. */
export type Recovery = 'repeats' | 'none' | 'invalid';

/** What follows an answer that says no more than its status, and a read that got no answer.
 * The sign-in page follows a 401, so a panel only waits. */
export const recoveryOfStatus = (status: number | null): Recovery =>
  status === 403 || status === 404 ? 'none' : status === 400 || status === 422 ? 'invalid' : 'repeats';

/** What is known about a read that fails. Times are milliseconds since 1970. */
export interface ReadFailure {
  recovery: Recovery;
  since: number;
  /** When the next attempt is due. Null while it waits for the connection, and when none follows. */
  next: number | null;
  /** The code from the program, the HTTP status, or `unreadable` for an answer that the page can't use. Null without an answer. */
  answer: string | null;
}

/** Something that isn't here because its read fails, and what is known about that. */
export interface MissingPart extends Partial<Pick<ReadFailure, 'since' | 'next' | 'answer'>> {
  /** Its name on the page. The whole page has none. */
  part?: string;
  /** The class of an error of the page, and where it was raised. */
  raised?: string;
  /** An older result stays. This is when it was read, or null when nobody knows. */
  shown?: number | null;
}
