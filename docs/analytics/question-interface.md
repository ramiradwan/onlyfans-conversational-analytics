<!-- CODE-VERIFY: Check ConversationQuestions.tsx, MessageCard.tsx, questionStore.ts, questionApi.ts, questionContract.ts and questionWindow.ts before changing behavior claims. -->

# Use conversation questions

The dates in Conversation questions apply only to that tab. The authenticated [question endpoints](question-endpoints.md) supply results and availability.

## Questions and dates

The question menu follows the server's availability response. Pricing stays disabled until its language-quality gate passes. The interface does not infer missing message types.

For reply and pricing questions, the end date includes that day up to the current time. Follow-up extends through the displayed analysis cutoff.

For **Conversations going quiet**, **Compare through** follows the latest minute covered by the initial reading or a finished catch-up until you choose a time. The reader compares the preceding two seven-day periods. A match shows both participant message counts and links to the last participant message in each week that had one. It requires enough saved history to assess both periods. The date and time controls use the browser's local timezone.

Previous and next controls fetch pages from the same snapshot. At most 50 page requests are retained for navigation. Only the current result page is stored. Conversation numbers identify rows on that page.

An empty result is separate from conversations whose status could not be determined. Partial history, expired history, and truncated calculations have separate notices. Internal identifiers and unverified server error text are not displayed.

## Sources and conversation history

Select a matching message to see its place in the chat. The card opens at its final size and requests the quote, chat name and nearby messages together. For a reply, the card shows the original in the bubble when available. A gap separates a more distant original from the nearby messages.

**Open chat** takes you to the highlighted message in the inbox. If the message has since disappeared, the inbox shows the latest messages in that chat. Closing the card returns focus to the selected source.

New arrivals trigger a check of the selected reference. Arrivals during a check request one follow-up at the newest revision. A deletion in the open conversation hides its text. A failed check clears the card's text without extending the answer's deadline.

Changing the account, session, question or dates clears the answer. New messages leave it in place. While the app reconnects, it cancels pending requests and disables asking. The answer stays visible for the same account and session. Page responses from a different snapshot are rejected. Late responses cannot restore cleared data. Leaving Analytics clears the answer and source. Server source links keep their original deadline.

Displayed results expire after 15 minutes or earlier source expiry. Paging does not extend that deadline. Source text is not written to browser storage, URLs, logs, or a client cache.

## Verify the interface

Run the frontend tests and build. `questionWire.test.ts` checks the client against synthetic responses from the authenticated SQLite endpoint fixture. Component and lifecycle tests cover unavailable and unknown results, pagination, source changes, expiry, and account isolation.

For the browser check, install the locked dependencies in `frontend` and `tools/visual-capture`. Start Vite from `frontend` with `npx vite --host 127.0.0.1 --port 5187 --strictPort --base /` and leave automatic browser opening disabled. Then run from the repository root:

```sh
node tools/visual-capture/question-interface.mjs /absolute/path/to/new-output
```

The test page uses synthetic responses and is not a production entry point. The check exercises keyboard submission, pagination, message context, inbox navigation, reconnection, arrivals, account changes, narrow layout, and accessibility. It records screenshots and a report.

These checks do not establish pricing accuracy, production message-type evidence, laptop capacity, or installer size. No model or dependency download is introduced by the interface.
