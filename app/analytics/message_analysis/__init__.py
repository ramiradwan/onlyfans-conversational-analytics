"""Analysis rows that follow the messages.

The rows are in the analytics file and the messages in another one, so a commit of the messages is always
ahead for a moment. Only ``MessageAnalysisFollower.read`` answers from rows. It has found both files at the same
state before, and that no message was removed after.
"""
