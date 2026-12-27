# TODO

- A file uploaded and never sent stays in Messages' `Attachments/messages-mcp` for good. Removing one needs proof that no
  attachment row points at it, since a sent file there is the Mac's only copy.
- A text edited or unsent after `texts.py` stored it keeps its first wording in Supabase: only new row ids are read.
- No CI: tests run only by hand (status-hub docs/CI.md has the pattern).
