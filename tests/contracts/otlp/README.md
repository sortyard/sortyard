# OTLP trace and metrics contract

The OpenTelemetry protocol definitions the trace and metrics exporters (`src/sortyard/telemetry.py`) and the
fake collector (`tests/fake_otlp.py`) are held to. The fake reads the message shapes from these
files at import; nothing about them is restated by hand. `tests/test_traces.py` holds the fake to
the official example and to the encoding rules below; `tests/test_metrics.py` does the same for
metrics.

- Source: <https://github.com/open-telemetry/opentelemetry-proto>, tag `v1.5.0`, files
  `opentelemetry/proto/{collector/trace/v1/trace_service,trace/v1/trace,common/v1/common,resource/v1/resource}.proto`
  and `examples/trace.json`, and for metrics
  `opentelemetry/proto/{collector/metrics/v1/metrics_service,metrics/v1/metrics}.proto` and
  `examples/metrics.json`, fetched from `https://raw.githubusercontent.com/open-telemetry/opentelemetry-proto/v1.5.0/<path>`.
- License: Apache-2.0 (the files keep their headers).
- Changes: none. SHA-256 of each file as fetched:

| File | SHA-256 |
| --- | --- |
| `opentelemetry/proto/collector/trace/v1/trace_service.proto` | `8b76d311c75f6eaee985dac358dd50ea98f77ec06a8022e299dcdb5c8c517a7a` |
| `opentelemetry/proto/trace/v1/trace.proto` | `94b0201460115874b71a0316ea7f9329f222a1afec9f811251f3a98c25bb5b45` |
| `opentelemetry/proto/common/v1/common.proto` | `6a75b9ff79bb37e502a16fd739294a29a4a6608eb07416f2187d05d7f3745e8e` |
| `opentelemetry/proto/resource/v1/resource.proto` | `eaaed42d4912ead1405d6bc16314e2b20f031f401e7fec70199c52f9311a3d86` |
| `examples/trace.json` | `f8f2870852b247f734a53ca7f022d4d942bd29732df54440494948af181bd373` |
| `opentelemetry/proto/collector/metrics/v1/metrics_service.proto` | `df560ad452c3c48c62c67590c4a0d968d4fddd0f404c3d9c189bafd1fc6bb724` |
| `opentelemetry/proto/metrics/v1/metrics.proto` | `51ece9232d9701882a659daf6cf955507776a7fd1629b8d1a6aba92634237252` |
| `examples/metrics.json` | `3577f5cea7a1ee84e3992533b6f93cb8c00e460c5061e3be6ea2682ab80a9262` |

What the `.proto` files do not say, and the fake takes from the OTLP specification's
"JSON Protobuf Encoding" (<https://opentelemetry.io/docs/specs/otlp/#json-protobuf-encoding>),
and "OTLP/HTTP Request" for the path:

- the request is `POST /v1/traces` (`POST /v1/metrics` for an `ExportMetricsServiceRequest`) with
  `Content-Type: application/json`; a success is 200 with an `ExportTraceServiceResponse` (or
  `ExportMetricsServiceResponse`; empty, or with `partialSuccess`);
- keys are the lowerCamelCase field names; `traceId`, `spanId` and `parentSpanId` (and a link's
  or an exemplar's ids) are hex strings, not base64; enums are integers; 64-bit integers may be decimal strings.
- a proto3 `optional` field (a histogram's `sum`, `min`, `max`) is encoded as any other field.
