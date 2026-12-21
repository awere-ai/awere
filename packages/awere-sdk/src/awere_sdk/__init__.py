"""The Python SDK for AWERE components (framework contract 1.0, spec S2 2.13).

    import awere_sdk as sdk

Schemas are classes (`sdk.Struct`, `sdk.Union`, `@sdk.schema`, `sdk.alias`), a
component is an `sdk.Component[Config, State]` with typed ports, timers, credentials and
data mounts, and `awere-sdk` (init, example, add, pack, check, schema sync, probe) turns a
project into packages with the `awere` command.
"""

import sys

if sys.version_info < (3, 12, 3):
    sys.stderr.write(
        f"awere-sdk: {sys.executable} is running Python {sys.version.split()[0]}. "
        "Python 3.12.3 or later is required. "
        "Activate the environment that has the component's dependencies or set "
        "launch.environment.PATH in the run spec.\n"
    )
    raise SystemExit(2)

from awere_sdk._component import (  # noqa: E402
    Batch,
    BoundCredential,
    BoundData,
    BoundIn,
    BoundOut,
    BoundRequest,
    BoundServe,
    BoundTimer,
    Component,
    Context,
    Credential,
    CredentialUse,
    Data,
    Image,
    In,
    Input,
    Out,
    Pending,
    Reply,
    Request,
    Requested,
    Serve,
    TaskContext,
    Timer,
    TimerEvent,
    View,
    task,
)
from awere_sdk._errors import (  # noqa: E402
    AuthorError,
    Fail,
    Invalid,
    NetworkError,
    Refuse,
    SchemaError,
    network_error,
)
from awere_sdk._errors import (
    DeclarationError as DeclarationError,
)
from awere_sdk._network import (  # noqa: E402
    Fetched,
    Fetching,
    FetchRequest,
    Mediated,
    Need,
)
from awere_sdk._scenario import (  # noqa: E402
    Injection,
    Scenario,
    ScenarioRequest,
    inject,
    send_request,
)
from awere_sdk._schemas import (  # noqa: E402
    Doc,
    Max,
    MaxLength,
    MediaTypes,
    Min,
    MinLength,
    Name,
    Pattern,
    Schema,
    Struct,
    Union,
    alias,
    field,
    library,
    namespace,
    schema,
)
from awere_sdk._transports import (  # noqa: E402
    httpx2_sync_transport,
    httpx2_transport,
    httpx_sync_transport,
    httpx_transport,
)
from awere_sdk._values import (  # noqa: E402
    ABSENT,
    Absent,
    DirectoryState,
    Duration,
    FileState,
    Object,
    Value,
)
from awere_sdk._version import __version__  # noqa: E402
from awere_sdk.canonical import JsonValue  # noqa: E402

__all__ = [
    "ABSENT",
    "Absent",
    "AuthorError",
    "Batch",
    "BoundCredential",
    "BoundData",
    "BoundIn",
    "BoundOut",
    "BoundRequest",
    "BoundServe",
    "BoundTimer",
    "Component",
    "Context",
    "Credential",
    "CredentialUse",
    "Data",
    "DirectoryState",
    "Doc",
    "Duration",
    "Fail",
    "Invalid",
    "FetchRequest",
    "Fetched",
    "Fetching",
    "FileState",
    "Image",
    "In",
    "Injection",
    "Input",
    "JsonValue",
    "Max",
    "MaxLength",
    "MediaTypes",
    "Mediated",
    "Min",
    "MinLength",
    "Name",
    "Need",
    "NetworkError",
    "Object",
    "Out",
    "Pattern",
    "Pending",
    "Refuse",
    "Reply",
    "Request",
    "Requested",
    "Scenario",
    "ScenarioRequest",
    "Schema",
    "SchemaError",
    "Serve",
    "Struct",
    "TaskContext",
    "Timer",
    "TimerEvent",
    "Union",
    "Value",
    "View",
    "__version__",
    "alias",
    "field",
    "httpx2_sync_transport",
    "httpx2_transport",
    "httpx_sync_transport",
    "httpx_transport",
    "inject",
    "library",
    "namespace",
    "network_error",
    "schema",
    "send_request",
    "task",
]
