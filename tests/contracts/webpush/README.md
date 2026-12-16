# Web Push: the vendored test vectors

The Web Push adapter (`src/sortyard/notify/adapters/webpush.py`) and the strict fake push
service (`tests/fake_push.py`) are both held to the two IETF RFCs that define the protocol, by
`tests/test_notify_webpush.py` (sy-notify-webpush-v2):

- `rfc8291-appendix-a.json`: RFC 8291, *Message Encryption for Web Push*
  (<https://www.rfc-editor.org/rfc/rfc8291>), Appendix A, "Intermediate Values for
  Encryption": the application server's and user agent's key pairs, the salt, the
  authentication secret, the plaintext and the final encrypted body (`aes128gcm`, RFC 8188,
  record size 4096). The adapter's encryption, given the keys and salt, produces `body`, and
  the fake's decryption of `body` gives the plaintext.
- `rfc8292-example.json`: RFC 8292, *Voluntary Application Server Identification (VAPID) for
  Web Push* (<https://www.rfc-editor.org/rfc/rfc8292>), section 2.4: the example `vapid`
  Authorization header's JWT (`t`) and public key (`k`), with the claims it carries. The
  fake's verifier accepts it (at a time before its `exp`) and refuses it with a byte changed.

Values are copied from the RFC text as published, base64url without padding; the intermediate
values (IKM, PRK, CEK, nonce) are dropped, the inputs and output kept.
