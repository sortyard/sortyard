# SMTP contract

The strict fake SMTP server (`fake_smtp.py`) the email channel adapter
(`src/sortyard/notify/adapters/email.py`, SY-DEC-042 Build entry 5) is held to in
`tests/test_notify_email.py`. Its contract is:

- **RFC 5321** (Simple Mail Transfer Protocol): the dialogue EHLO, STARTTLS (RFC 3207), AUTH
  PLAIN and LOGIN (RFC 4954, required after TLS and before MAIL), MAIL, RCPT, DATA (with
  dot-stuffing and the `.` terminator), RSET, NOOP and QUIT, and its reply codes: 2xx success,
  4xx transient, 5xx permanent. A command line over 512 octets (4.5.3.1.4) is answered 500; an
  AUTH response line may run to 12288 (RFC 4954 4). A MAIL FROM or RCPT TO whose path is not one `<local@domain>`
  Mailbox (4.1.2: a Dot-string or Quoted-string local part, a domain or address literal) is
  answered 501, checked before any reply a test sets for RCPT; the path ends at the first `>` outside a quoted string, so
  `"first last"@example.org` is a mailbox.
- **RFC 5322** (Internet Message Format): a message is accepted only with a `Message-ID` that is
  one `<left@right>` msg-id (3.6.4), a `Date` that is a date-time (3.3) on a real calendar date (its day-of-week, if given, the right one; a year of 1900 or later; zone minutes 00-59), a `From` equal to the
  configured sender, a `List-Unsubscribe` that is one literal `<URL>` of RFC 3986 characters and valid `%HH` escapes only, http(s) with an authority that parses (a host, a numeric port) or
  mailto a mailbox (RFC 2369), each of these four fields exactly once (3.6), no whitespace but space and tab around a field value (2.2.3), the List-Unsubscribe value not continued on a folded line, no header line over 998 characters (2.1.1) and no encoded word
  over 75 (RFC 2047 2); otherwise DATA is answered 554. A message
  the checks cannot parse is answered 554 too; nothing raises out of DATA handling.

The server runs in-process on the standard library (`socketserver`, `ssl`), with a throwaway
test certificate made with `cryptography` for `localhost` and `127.0.0.1`. Tests set a reply to
RCPT or AUTH (`rcpt_reply`, `auth_reply`) or drop the connection mid-DATA (`drop_in_data`).
