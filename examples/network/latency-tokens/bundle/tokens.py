"""A latency model from tokens, for model APIs that answer an OpenAI-style `usage`
(spec S4 4.5.7 item 3, S9 9.6.9): a network package with a duration interface.

Ordinary server code with no AWERE code and nothing but the standard library. The
mediator posts each exchange of a route that names this model to `/duration`, as
`{"parameters", "request", "response"}` with bodies in base64, and reads back
`{"duration": TEXT}`, an exact rational number of seconds, rounded up to whole
nanoseconds:

    duration = base + per_input_token * prompt_tokens + per_output_token * completion_tokens

The counts come from the JSON reply's `usage` (`prompt_tokens` and
`completion_tokens`, or `input_tokens` and `output_tokens`). A reply with no count,
one that is no JSON, a streamed one, or no reply at all costs `base` alone. The
parameters are exact rationals as text ("n" or "n/d"); the defaults are in the
package's manifest, and a route overrides them:

    "duration_source": {"kind": "declared",
                        "model": {"package": "tokens",
                                  "parameters": {"per_output_token": "1/40"}}}

    GET  /healthz     200, once it serves (the package's readiness)
    POST /duration    the duration of one exchange
"""

import base64
import json
import sys
from fractions import Fraction
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PARAMS = ("base", "per_input_token", "per_output_token")
COUNTS = (
    ("prompt_tokens", "completion_tokens"),
    ("input_tokens", "output_tokens"),
)


def rational(text: object) -> Fraction:
    """An exact rational from `n` or `n/d`; anything else is refused."""
    if not isinstance(text, str):
        raise ValueError(f"{text!r} is no rational text")
    numerator, _, denominator = text.partition("/")
    if not numerator.isdigit() or (denominator and not denominator.isdigit()):
        raise ValueError(f"{text!r} is no rational text")
    return Fraction(int(numerator), int(denominator or "1"))


def text_of(value: Fraction) -> str:
    """The duration's text, rounded up to whole nanoseconds, as the framework requires."""
    value = Fraction(-(-value.numerator * 10**9 // value.denominator), 10**9)
    if value.denominator == 1:
        return str(value.numerator)
    return f"{value.numerator}/{value.denominator}"


def tokens(reply: object) -> tuple[int, int] | None:
    """The input and output token counts of a reply's `usage`, None without them."""
    if not isinstance(reply, dict) or reply.get("body") is None:
        return None
    try:
        document = json.loads(base64.b64decode(reply["body"]))
    except ValueError:
        return None
    usage = document.get("usage") if isinstance(document, dict) else None
    if not isinstance(usage, dict):
        return None
    for given, made in COUNTS:
        inputs, outputs = usage.get(given), usage.get(made)
        if isinstance(inputs, int) and isinstance(outputs, int):
            if inputs >= 0 and outputs >= 0 and not isinstance(inputs, bool):
                return inputs, outputs
    return None


def duration(parameters: dict[str, object], reply: object) -> Fraction:
    """The duration of an exchange whose reply is `reply` (`{status, headers, body}`
    or None), under `parameters`."""
    base, per_input, per_output = (rational(parameters[name]) for name in PARAMS)
    counted = tokens(reply)
    if counted is None:
        return base
    return base + per_input * counted[0] + per_output * counted[1]


class Model(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _answer(self, status: int, document: object) -> None:
        body = json.dumps(document).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path == "/healthz":
            self._answer(200, {"ok": True})
        else:
            self._answer(404, {"error": "not found"})

    def do_POST(self) -> None:
        length = int(self.headers.get("content-length") or 0)
        data = self.rfile.read(length)
        if self.path != "/duration":
            self._answer(404, {"error": "not found"})
            return
        try:
            asked = json.loads(data)
            found = duration(asked["parameters"], asked.get("response"))
        except (ValueError, KeyError, TypeError) as error:
            self._answer(400, {"error": str(error)})
            return
        self._answer(200, {"duration": text_of(found)})

    def log_message(self, format: str, *args: object) -> None:
        pass


def main() -> None:
    port = int(sys.argv[sys.argv.index("--port") + 1])
    ThreadingHTTPServer(("127.0.0.1", port), Model).serve_forever()


if __name__ == "__main__":
    main()
