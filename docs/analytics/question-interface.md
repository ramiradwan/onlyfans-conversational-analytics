<!-- CODE-VERIFY: Check ConversationQuestions.tsx, QuestionSourceDialog.tsx, questionStore.ts, questionApi.ts, questionContract.ts and questionWindow.ts before changing behavior claims. -->

# Use conversation questions

Analytics has Summary and Conversation questions tabs. Question dates apply only to the question tab. The authenticated [question endpoints](question-endpoints.md) supply results and availability.

## Questions and dates

The question menu follows the server's availability response. Pricing stays disabled until its language-quality gate passes. The interface does not infer missing message types.

For reply and pricing questions, the end date includes that day up to the current time. Follow-up extends through the displayed analysis cutoff.

For **Conversations going quiet**, choose the time to compare through. It defaults to the minute of the account's latest recorded history coverage when available. The reader compares the preceding two seven-day periods. A match shows both participant message counts and links to the last participant message in each week that had one. It requires enough saved history to assess both periods. The date and time controls use the browser's local timezone.

Previous and next controls fetch pages from the same snapshot. At most 50 page requests are retained for navigation. Only the current result page is stored. Conversation numbers identify rows on that page.

An empty result is separate from conversations whose status could not be determined. Partial history, expired history, and truncated calculations have separate notices. Internal identifiers and unverified server error text are not displayed.

## Sources and conversation history

Select a matching message to resolve its current source. Open conversation then loads saved messages from the existing history API. Older pages replace the current page. Text is rendered as text, never as HTML.

The matching message remains above the conversation history, even when it is outside the latest page. When messages arrive, the dialog keeps the quote and history visible while it checks the original reference. Arrivals during a check request one follow-up at the newest revision. A late reply cannot reveal new text until that check passes. A failed check clears both texts and shows the quote error without changing the answer or its deadline.

A deletion of the quote, a visible message or its conversation hides the text immediately. A gap, resync or disconnect does the same. The dialog keeps its size and checks the reference again before restoring any open history.

Changing the account, session, question or dates clears the answer. New messages leave it in place. While the app reconnects, it cancels pending requests and disables asking. The answer stays visible for the same account and session. Page responses from a different snapshot are rejected. Late responses cannot restore cleared data. Leaving Analytics clears the answer and source. Server source links keep their original deadline.

Displayed results expire after 15 minutes or earlier source expiry. Paging does not extend that deadline. Source text is not written to browser storage, URLs, logs, or a client cache.

## Verify the interface

Run the frontend tests and build. `questionWire.test.ts` checks the client against synthetic responses from the authenticated SQLite endpoint fixture. Component and lifecycle tests cover unavailable and unknown results, pagination, source changes, expiry, and account isolation.

For the browser check, install the locked dependencies in `frontend` and `tools/visual-capture`. Start Vite from `frontend` with `npx vite --host 127.0.0.1 --port 5187 --strictPort --base /` and leave automatic browser opening disabled. Then run from the repository root:

```sh
node tools/visual-capture/question-interface.mjs /absolute/path/to/new-output
```

The test page uses synthetic responses and is not a production entry point. The check exercises keyboard submission, pagination, source text, history loading, reconnection, arrivals, account changes, narrow layout, and accessibility. It records screenshots and a report.

These checks do not establish pricing accuracy, production message-type evidence, laptop capacity, or installer size. No model or dependency download is introduced by the interface.
