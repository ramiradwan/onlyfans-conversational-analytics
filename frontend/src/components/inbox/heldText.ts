/**
 * Text that can be from before a removal keeps its room and cannot be read. A focused control stays in place
 * without its content. The text of a link belongs to the message.
 */
export const heldText = {
  '&:not(:focus)': { visibility: 'hidden' },
  '& *': { visibility: 'hidden' },
  '& :focus:not(a)': { visibility: 'visible' },
} as const;
