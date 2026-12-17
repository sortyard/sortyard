# SMTP contract

The strict fake SMTP server (`fake_smtp.py`) the email channel adapter
(`src/sortyard/notify/adapters/email.py`, SY-DEC-042 Build entry 5) is held to in
`tests/test_notify_email.py`. Its contract is:

- **RFC 5321** (Simple Mail Transfer Protocol): the dialogue EHLO, STARTTLS (RFC 3207), AUTH
  PLAIN and LOGIN (RFC 4954, required after TLS and before MAIL), MAIL, RCPT, DATA (with
  dot-stuffing and the `.` terminator), RSET, NOOP and QUIT, and its reply codes: 2xx success,
  4xx transient, 5xx permanent. A MAIL FROM or RCPT TO whose path is not one `<local@domain>`
  Mailbox (4.1.2: a Dot-string or Quoted-string local part, a domain or address literal) is
  answered 501.
- **RFC 5322** (Internet Message Format): a message is accepted only with a `Message-ID`, a
  `Date`, a `From` equal to the configured sender, and a `List-Unsubscribe` (RFC 2369);
  otherwise DATA is answered 554.

The server runs in-process on the standard library (`socketserver`, `ssl`), with a throwaway
test certificate made with `cryptography` for `localhost` and `127.0.0.1`. Tests set a reply to
RCPT or AUTH (`rcpt_reply`, `auth_reply`) or drop the connection mid-DATA (`drop_in_data`).
