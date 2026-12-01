"""One reading from vision-node (contract 1.2.0, POST /v1/vlm/snapshot, mode yesno, with the presence node's own secret).

A reading is one of:
  YES / NO      the node answered about the current frame
  NO_NEWS       the node is reachable but gave no information (busy or rate limited, or it answered "unsure")
  UNREACHABLE   anything else: off, timeout, refused secret, no frame, error, or a response that is not exactly the contract's
Only YES and NO say anything about the room. Nothing the node sends is ever logged."""
from __future__ import annotations

import httpx

YES, NO, NO_NEWS, UNREACHABLE = "yes", "no", "no_news", "unreachable"
_KEYS = {"source_id", "mode", "answer", "frame_age_ms", "latency_ms", "queue_ms"}
MAX_BYTES = 4096


class VisionProbe:
    def __init__(self, url: str, secret: str, source_id: str, question: str, timeout_s: float = 30.0,
                 client: httpx.Client | None = None):
        if not secret:
            raise ValueError("a vision secret is required")
        self._url, self._secret = url.rstrip("/"), secret
        self.source_id, self.question, self.timeout_s = source_id, question, timeout_s
        self._http = client or httpx.Client(timeout=timeout_s, follow_redirects=False)
        self.reason = ""                                     # fixed code of the last non-answer, for one log line

    def __repr__(self) -> str:                               # never the secret
        return f"<VisionProbe {self._url} {self.source_id}>"

    def read(self) -> str:
        self.reason = ""
        body = {"source_id": self.source_id, "mode": "yesno", "question": self.question,
                "timeout_ms": int(min(25000, max(1000, self.timeout_s * 1000 - 1000)))}
        try:
            r = self._http.post(self._url + "/v1/vlm/snapshot", json=body, headers={"X-Service-Secret": self._secret})
        except httpx.HTTPError as e:
            return self._fail("timeout" if isinstance(e, httpx.TimeoutException) else "unreachable")
        if r.status_code == 429:
            self.reason = "busy"
            return NO_NEWS
        if r.status_code != 200 or len(r.content) > MAX_BYTES:
            return self._fail(f"http_{r.status_code}")
        try:
            data = r.json()
        except ValueError:
            return self._fail("invalid_response")
        if not isinstance(data, dict) or set(data) != _KEYS or data["source_id"] != self.source_id or data["mode"] != "yesno":
            return self._fail("invalid_response")
        answer = data["answer"]
        if answer == "yes":
            return YES
        if answer == "no":
            return NO
        if answer == "unsure":
            self.reason = "unsure"
            return NO_NEWS
        return self._fail("invalid_response")

    def _fail(self, reason: str) -> str:
        self.reason = reason
        return UNREACHABLE

    def close(self) -> None:
        self._http.close()
