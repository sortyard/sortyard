# OTLP trace contract

The OpenTelemetry protocol definitions the trace exporter (`src/sortyard/telemetry.py`) and the
fake collector (`tests/fake_otlp.py`) are held to. The fake reads the message shapes from these
files at import; nothing about them is restated by hand. `tests/test_traces.py` holds the fake to
the official example and to the encoding rules below.

- Source: <https://github.com/open-telemetry/opentelemetry-proto>, tag `v1.5.0`, files
  `opentelemetry/proto/{collector/trace/v1/trace_service,trace/v1/trace,common/v1/common,resource/v1/resource}.proto`
  and `examples/trace.json`, fetched from `https://raw.githubusercontent.com/open-telemetry/opentelemetry-proto/v1.5.0/<path>`.
- License: Apache-2.0 (the files keep their headers).
- Changes: none. SHA-256 of each file as fetched:

| File | SHA-256 |
| --- | --- |
| `opentelemetry/proto/collector/trace/v1/trace_service.proto` | `8b76d311c75f6eaee985dac358dd50ea98f77ec06a8022e299dcdb5c8c517a7a` |
| `opentelemetry/proto/trace/v1/trace.proto` | `94b0201460115874b71a0316ea7f9329f222a1afec9f811251f3a98c25bb5b45` |
| `opentelemetry/proto/common/v1/common.proto` | `6a75b9ff79bb37e502a16fd739294a29a4a6608eb07416f2187d05d7f3745e8e` |
| `opentelemetry/proto/resource/v1/resource.proto` | `eaaed42d4912ead1405d6bc16314e2b20f031f401e7fec70199c52f9311a3d86` |
| `examples/trace.json` | `f8f2870852b247f734a53ca7f022d4d942bd29732df54440494948af181bd373` |

What the `.proto` files do not say, and the fake takes from the OTLP specification's
"JSON Protobuf Encoding" (<https://opentelemetry.io/docs/specs/otlp/#json-protobuf-encoding>),
and "OTLP/HTTP Request" for the path:

- the request is `POST /v1/traces` with `Content-Type: application/json`; a success is 200 with an
  `ExportTraceServiceResponse` (empty, or with `partialSuccess`);
- keys are the lowerCamelCase field names; `traceId`, `spanId` and `parentSpanId` (and a link's
  ids) are hex strings, not base64; enums are integers; 64-bit integers may be decimal strings.
