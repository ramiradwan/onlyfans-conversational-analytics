import { componentTokens } from '../../theme';

const { conversationPaneMinWidth, insightsPaneMinWidth } = componentTokens.inbox;

/** The list and the card keep their widths, so only the chat gives and takes room. */
export const columnWidths = {
  list: `max(${conversationPaneMinWidth}, 22%)`,
  chat: 'minmax(0, 1fr)',
  card: `max(${insightsPaneMinWidth}, 22%)`,
} as const;

/**
 * A column stands beside the chat only where the chat keeps about 28rem. The card moves into the chat first, then the list.
 * The columns grow with the text size of the browser, and so do these limits. They are 1168 and 900 px at the usual size.
 */
export const cardInChat = '@media (max-width: 72.99em)';
export const oneColumn = '@media (max-width: 56.24em)';
