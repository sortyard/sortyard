// The dependency-free QR encoder round-trips through an independent decoder
// (jsQR, dev-only) across versions and error-correction levels.
import { describe, expect, it } from "vitest";
import jsQR from "jsqr";
import { encodeQr, qrPath, type Ecc } from "./qr";

function decode(text: string, ecc: Ecc) {
  const qr = encodeQr(text, ecc);
  const scale = 3;
  const quiet = 4;
  const dim = (qr.size + quiet * 2) * scale;
  const px = new Uint8ClampedArray(dim * dim * 4).fill(255);
  for (let y = 0; y < qr.size; y++)
    for (let x = 0; x < qr.size; x++) {
      if (!qr.modules[y][x]) continue;
      for (let dy = 0; dy < scale; dy++)
        for (let dx = 0; dx < scale; dx++) {
          const o = (((y + quiet) * scale + dy) * dim + (x + quiet) * scale + dx) * 4;
          px[o] = px[o + 1] = px[o + 2] = 0;
        }
    }
  return { qr, out: jsQR(px, dim, dim, { inversionAttempts: "dontInvert" }) };
}

const AUTHORIZE =
  "https://claude.ai/oauth/authorize?code=true&client_id=9d1c250a-e61b-44d9-88bf-1234567890ab&response_type=code" +
  "&redirect_uri=https%3A%2F%2Fplatform.claude.com%2Foauth%2Fcode%2Fcallback&scope=org%3Acreate_api_key+user%3Aprofile" +
  "+user%3Ainference&code_challenge=abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG&code_challenge_method=S256&state=teststate1234567890";

describe("encodeQr", () => {
  it("encodes the real-world sign-in URLs so a phone can scan them", () => {
    for (const url of ["https://auth.openai.com/codex/device", AUTHORIZE]) {
      const { out } = decode(url, "M");
      expect(out?.data).toBe(url);
    }
  });

  it("round-trips across versions and all four ECC levels", () => {
    const levels: Ecc[] = ["L", "M", "Q", "H"];
    for (const ecc of levels)
      for (const n of [1, 10, 17, 30, 60, 100, 150, 220, 300, 420, 560]) {
        const text = Array.from({ length: n }, (_, i) => "abcXYZ0189-_/:?=&%"[(i * 7 + n) % 18]).join("");
        const res = decode(text, ecc);
        expect(res.out?.data, `ecc ${ecc} len ${n} v${(res.qr.size - 17) / 4}`).toBe(text);
      }
  });

  it("picks the smallest version and emits merged path runs", () => {
    expect(encodeQr("hi", "M").size).toBe(21); // version 1
    const d = qrPath(encodeQr("hi", "M"));
    expect(d.startsWith("M4 4h7")).toBe(true); // top row of the top-left finder
  });

  it("rejects text beyond version 40", () => {
    expect(() => encodeQr("x".repeat(3000), "H")).toThrow(RangeError);
  });
});
