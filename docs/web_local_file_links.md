# Local files linked in agent replies

Pentacle Web turns absolute local-file Markdown links in assistant prose into a
read-only open action. The link opens in a new tab, preserving the conversation
and its scroll position. Other links, code spans, plain path mentions, cards and
attachments keep their existing behavior.

## Event identity and access

The browser sends the stream ID, session generation, daemon event sequence, the
complete target from the displayed link, and preview or download mode. It does
not send a host or an unmatched path. The server uses the authenticated chat
client to read that exact event through the existing chat-history operation,
then matches the target against the file actions on the same display nodes
that the timeline renders. Compact operator answers have no file actions.
Fenced examples stay literal across blank lines.

The existing Web authentication runs before the route. On an identity host the
route admits only the operator viewer, as private files do; on a token or
loopback host it applies the host's login or loopback check. It does not add a
separate visibility or provenance lookup: if the existing history read returns
the identified message, the listed file can be opened. This keeps the read
behavior aligned with the history already served to Web.

POSIX absolute paths and mounted Windows drive paths are resolved on the host
identified by the server-verified source stream. Native assistant rows use the
host from the returned event stream; a peer `TELL` uses the verified sender in
the same history read's input provenance. Drive paths map to
`/mnt/<drive>/...`, and the reader opens them only while `/mnt/<drive>` is a
mount point; an unmounted drive reports that the drive is unavailable. An
explicit `/mnt/...` link is read as an ordinary POSIX path. Valid percent
escapes are decoded and a literal `%` stays as written; a bare destination may
hold balanced parentheses. Pentacle's own routes (including `/` and `/login`),
fragments, network shares and external URLs are not treated as files.
`:line` references prefer a literal filename with that suffix, then fall back
to the underlying file.

## Preview and download

Downloads stream bytes from the producing host using a local file descriptor or
the configured non-interactive host transport. Reads require a regular file and
are bounded by backpressure and a limit on concurrent readers. If the client
disconnects during the history read, the route skips opening the file. A later
disconnect closes the acquired local reader or remote process. Downloads are attachments with
`nosniff` and private, no-store cache headers.

CSV preview accepts UTF-8 input up to 4 MiB and shows up to 400 records, 80
columns and 20,000 cells. XLSX preview accepts input up to 16 MiB, at most 64
worksheets, 1,500 cells per sheet and 40,000 cells total. XML, archive entries,
decompression ratios, parser time and preview output are also bounded. A
workbook opens on a sheet named `Bid intake` when present. Values, cached formula
results and uncached formulas are displayed as text. The preview does not run
macros or fetch external workbook relationships. Unsupported, malformed or
over-budget previews offer the unchanged original download when it is available.

All file and workbook content is rendered as data. Preview pages use a restrictive
content security policy, and downloads use attachment disposition so active
formats do not run in the Pentacle origin.
