"""Explain refusals that need more than the literal text at the call site.

NOTES supplies a reason or fix where the producer uses a runtime value.
An empty string keeps the source field. CASES pairs the alternatives when
a code has several causes that need an explanation.
"""

NOTES = {
    "absolute_form_on_base": (
        "A base listener received an absolute-form HTTP target.",
        "Send a path to the base listener, or use the proxy listener for an absolute URL.",
    ),
    "address_literal": (
        "The request targets an address literal that has no explicit private route.",
        "Use a granted host name or declare a permitted private-address route.",
    ),
    "authority_invalid": (
        "The HTTP authority is invalid.",
        "Supply a valid hostname and port.",
    ),
    "authority_mismatch": (
        "The request names a different authority from its connection or route.",
        "Keep the request URL, Host and CONNECT authority consistent.",
    ),
    "authority_missing": (
        "The HTTP request supplied no authority.",
        "Send an authority in the request URL or Host header.",
    ),
    "awere_document_missing": (
        "The command produced no JSON document",
        "Read the standard error output and check that the framework version matches the SDK",
    ),
    "awere_document_unexpected": (
        "The command returned a different document format from the one requested",
        "Select the matching AWERE executable and retry the SDK operation that expects that document.",
    ),
    "awere_stream_incomplete": (
        "The command's event stream ended before its final result.",
        "Inspect the exit status and stderr. Read the run from disk before deciding whether to retry.",
    ),
    "bare_line_break": (
        "The HTTP head contained an invalid line break.",
        "Send CRLF-delimited HTTP/1.1.",
    ),
    "body_too_large": (
        "A request or reply exceeded the body size limit.",
        "Reduce the body or choose a route with a sufficient max_body.",
    ),
    "change_after_end": (
        "The requested input time is at or after the logical end.",
        "Choose a time before the end or plan a run with a later end.",
    ),
    "change_before_tau": (
        "The change would reach a component in its past (S4 4.11.3).",
        "Choose an admissible time at or after the checkpoint boundary.",
    ),
    "checkpoint_after_end": (
        "The requested cut falls beyond the run's logical end.",
        "Schedule the checkpoint before the logical end.",
    ),
    "config_check_failed": (
        "The component rejected initialization because its config check failed.",
        "Correct the configuration at the JSON pointer in the failure detail.",
    ),
    "connect_with_body": (
        "An HTTP CONNECT request supplied a body.",
        "Establish the tunnel with a bodyless CONNECT request.",
    ),
    "credential_channel_refused": (
        "The request tried to supply a credential through an unsupported position.",
        "Send the placeholder at the header, query or body position declared by the component.",
    ),
    "credential_placeholder_required": (
        "A credentialed exchange is missing its granted placeholder.",
        "Send the placeholder from the component's configured environment variable or file.",
    ),
    "decoding_failed": (
        "The mediator could not decode the response body.",
        "Check the provider's Content-Encoding and compressed body.",
    ),
    "duplicate_timer_id": (
        "Two timers in a return share an id.",
        "Return at most one timer for each id.",
    ),
    "dynamic_instance_request_invalid": (
        "The dynamic-instance request does not satisfy the framework port contract.",
        "Use the declared dynamic group and the built-in request schema.",
    ),
    "eager_end": (
        "An eager call tried to end the run.",
        "Return an end from a regular advance call.",
    ),
    "eager_output": (
        "An eager call tried to send an output.",
        "Send outputs in a regular advance call.",
    ),
    "eager_timer_before_next_event": (
        "An eager call scheduled a timer before the next event.",
        "Schedule the timer at or after the announced next event.",
    ),
    "encoding_unsupported": (
        "The mediator cannot decode the response's content encoding.",
        "Have the provider send a supported encoding or an uncompressed response.",
    ),
    "experiment_journal_invalid": (
        "The installation journal is unreadable or cannot be reconciled with the current index.",
        "Follow the refusal's remedy for the journal or index.",
    ),
    "failed": (
        "The network mediator encountered an unexpected error while handling a live request.",
        "Inspect the request and its settlement with `awere read network RUN` before retrying.",
    ),
    "head_too_large": (
        "The HTTP header section exceeded the parser limit.",
        "Reduce the aggregate header size.",
    ),
    "history_unavailable": (
        "The source holds a checkpoint without the journal history the command needs.",
        "Import the corresponding full run export.",
    ),
    "host_not_started": (
        "The system refused to start the host program",
        "Depending on the reported cause, repack with a program built for the target "
        "platform, make the program executable, add a shebang, install the interpreter "
        "it names, or correct the reported system error",
    ),
    "host_required": (
        "The HTTP request has no Host header.",
        "Send the Host header for the selected route.",
    ),
    "length_and_coding": (
        "An HTTP message sent both Content-Length and Transfer-Encoding.",
        "Use one framing method.",
    ),
    "length_invalid": (
        "Content-Length is invalid.",
        "Send the nonnegative decimal byte count.",
    ),
    "line_too_long": (
        "An HTTP start line or header line exceeded the parser limit.",
        "Shorten the line.",
    ),
    "method_invalid": (
        "The HTTP method token is malformed.",
        "Send a valid HTTP method.",
    ),
    "method_not_allowed": (
        "The method is outside the route's policy.",
        "Use a listed method or amend methods if the route should allow it.",
    ),
    "name_invalid": ("An HTTP field name is invalid.", "Use a valid HTTP field name."),
    "no_route": (
        "The source has no route for the request authority.",
        "Grant the source a matching route and use its scheme and port.",
    ),
    "obsolete_folding": (
        "A folded HTTP header is invalid.",
        "Send each header value on one line.",
    ),
    "output_at_bound_time": (
        "The return emitted at a bound where equality is forbidden.",
        "Send the output at a time strictly beyond the bound.",
    ),
    "output_below_lower_bound": (
        "An output's time is below the announced lower bound.",
        "Correct the declared lookahead or the output delay using the times in the diagnostic.",
    ),
    "output_on_framework_port": (
        "The host emitted directly on a framework-reserved port.",
        "Use the SDK operation for that framework port.",
    ),
    "output_receiver_unknown": (
        "The output named an unknown receiver.",
        "Use the instance handle supplied by the framework.",
    ),
    "outside_execution": (
        "A network request arrived outside an open advance execution.",
        "Move the request into a handler called during advance.",
    ),
    "package_lost": (
        "The selected network package stopped before a reply could be read.",
        "Inspect the package's logs and restart or rebuild the package before retrying.",
    ),
    "path_not_allowed": (
        "The path is outside the route's policy.",
        "Use a listed path or extend paths to authorize it.",
    ),
    "placeholder_out_of_scope": (
        "The placeholder was sent to an authority or path outside the identity scope.",
        "Use the granted endpoint or correct its credential scope.",
    ),
    "query_not_allowed": (
        "A query name is absent from the route's allow-list.",
        "Remove the parameter or explicitly add its name to query.",
    ),
    "release_not_packed": (
        "",
        "Pack the release with awere release pack before opening the packed layout.",
    ),
    "repeated_length": (
        "More than one Content-Length was sent.",
        "Send a single Content-Length.",
    ),
    "reply_fields_on_message_port": (
        "An ordinary message used fields reserved for replies.",
        "Remove reply fields or send the response through a declared reply port.",
    ),
    "reply_malformed": (
        "The parsing process could not deliver the credential process's result as a reply.",
        "Inspect the settlement to see whether the upstream exchange completed before retrying.",
    ),
    "reply_unknown_request": (
        "The reply names a request that is no longer pending or was never sent.",
        "Reply once using the handle for the live request.",
    ),
    "request_id_reused": (
        "Two requests claimed the same id.",
        "Use a fresh id for every request within the instance.",
    ),
    "request_line_invalid": (
        "The HTTP request line is malformed.",
        "Send a method, target and supported HTTP version separated by spaces.",
    ),
    "request_without_id": (
        "A request port sent a value without a request id.",
        "Use the request operation to allocate or attach an id.",
    ),
    "upstream_response_truncated": (
        "The connection ended before the complete HTTP response arrived.",
        "Check the provider's response framing and settlement before a retry.",
    ),
    "route_denied": (
        "The selected route explicitly denies access.",
        "Grant a real, package or recording target if the request should be allowed.",
    ),
    "source_buffer": (
        "The per-source buffer could not hold the exchange.",
        "Reduce response size or concurrency, then check the journal for the external outcome before retrying.",
    ),
    "source_connections": (
        "The source reached its concurrent connection limit.",
        "Close unused connections and reduce concurrency.",
    ),
    "stamp_not_t_end": (
        "The output timestamp differs from the advance return's end time.",
        "Stamp the output at the reported t_end.",
    ),
    "upstream_status_line_invalid": (
        "The upstream HTTP status line is invalid.",
        "Use a provider or package that sends a valid HTTP/1.1 response.",
    ),
    "substitution_failed": (
        "The mediator could not apply a substitution to the response.",
        "Check the substitution rule and the provider's response fields.",
    ),
    "substitution_not_json": (
        "A JSON substitution received an invalid JSON body.",
        "Supply a JSON response or use a substitution for the actual response format.",
    ),
    "substitution_type": (
        "The substitution's selected value has the wrong JSON type.",
        "Update the rule to select the expected value type.",
    ),
    "t_end_before_batch": (
        "The return ends before its input batch.",
        "Report an end time at or after the batch time.",
    ),
    "t_end_beyond_bound": (
        "The return ends beyond its granted time bound.",
        "Keep the advance return within the granted interval.",
    ),
    "t_end_missing": (
        "An advance return that requires t_end omitted it.",
        "Report the call's logical end time.",
    ),
    "t_end_unexpected": (
        "An advance return supplied t_end where it is forbidden.",
        "Omit t_end for that kind of call.",
    ),
    "target_invalid": (
        "The request used an invalid HTTP target.",
        "Use a valid path, absolute URL or CONNECT authority for the listener.",
    ),
    "task_tag_invalid": (
        "The mediator could not parse the SDK task tags.",
        "Let the SDK transport set the task and sequence tags.",
    ),
    "timeout": (
        "The route's wall deadline elapsed.",
        "Inspect the settlement before retrying. Increase timeout only when the upstream exchange needs it.",
    ),
    "timer_before_t_end": (
        "A returned timer precedes the call's end time.",
        "Schedule it at or after t_end.",
    ),
    "tls_unavailable": (
        "The mediator could not start TLS.",
        "Use an AWERE environment with TLS support and check the configured CA and scheme.",
    ),
    "too_many_chunks": (
        "The HTTP body contained too many chunks.",
        "Send fewer chunks or use Content-Length.",
    ),
    "too_many_headers": (
        "The HTTP request or response has too many fields.",
        "Remove unused HTTP headers.",
    ),
    "transfer_coding": (
        "The HTTP transfer coding is unsupported.",
        "Use chunked transfer coding or supply a Content-Length.",
    ),
    "tunnel_required": (
        "HTTPS requires an established tunnel on this listener.",
        "Use CONNECT to the HTTPS route through the proxy.",
    ),
    "upgrade_refused": (
        "The HTTP connection requested an unsupported protocol upgrade.",
        "Keep the exchange on HTTP/1.1.",
    ),
    "upstream_certificate": (
        "The upstream certificate failed verification.",
        "Supply a certificate for the route name and a CA trusted by the invoker.",
    ),
    "upstream_failed": (
        "The mediator could not complete the upstream exchange.",
        "Check provider availability and inspect the settlement before retrying.",
    ),
    "value_invalid": (
        "An HTTP header field value is invalid.",
        "Remove invalid control characters from the field value.",
    ),
    "version_refused": (
        "The HTTP version is unsupported.",
        "Use HTTP/1.1 through the mediator.",
    ),
    "websocket_unsupported": (
        "The connection requested a WebSocket upgrade.",
        "Use an HTTP request and response supported by the mediator.",
    ),
}

# S5's parsers emit a reason and the exact field or frame that violated the contract.
PROTOCOL_CODES = frozenset(
    """
answer_invalid bounds_exceeded call_in_flight chunk_before_welcome chunk_interleaved
chunk_offset_invalid chunk_overrun chunk_size_invalid chunk_unsolicited connection_invalid
correlation_invalid end_time_invalid envelope_invalid evidence_context_invalid
evidence_sequence evidence_window_exceeded failure_class_invalid feature_unsupported
frame_empty frame_kind_unknown frame_oversized frame_truncated heartbeat_sequence_invalid
id_order_invalid message_direction_invalid message_kind_unknown message_order_invalid
message_scope_invalid output_objects_invalid output_port_invalid output_schema_invalid
peer_refused reply_to_invalid request_id_invalid timers_invalid traffic_after_closed
want_scope_invalid welcome_invalid
""".split()
)

# Shared HTTP request and response checks have two public spellings.
for _code in (
    "bare_line_break",
    "body_too_large",
    "chunk_invalid",
    "head_too_large",
    "length_and_coding",
    "length_invalid",
    "line_too_long",
    "name_invalid",
    "obsolete_folding",
    "repeated_length",
    "too_many_chunks",
    "too_many_headers",
    "transfer_coding",
    "upgrade_refused",
    "value_invalid",
):
    _reason = (
        "An HTTP body has invalid chunk framing."
        if _code == "chunk_invalid"
        else NOTES[_code][0]
    )
    NOTES[f"upstream_{_code}"] = (
        f"The upstream HTTP response was refused. {_reason}".strip(),
        "Check the provider's HTTP response and the recorded settlement before retrying.",
    )

NOTES.update(
    {
        "message_malformed": (
            "The broker could not read a message from the mediator.",
            "Check that the framework and its mediator come from the same installation.",
        ),
        "response_truncated": (
            "Internal parser code for `upstream_response_truncated`.",
            NOTES["upstream_response_truncated"][1],
        ),
        "status_line_invalid": (
            "Internal parser code for `upstream_status_line_invalid`.",
            NOTES["upstream_status_line_invalid"][1],
        ),
        "address_refused": (
            "The broker rejected the address or the destination refused the connection.",
            "Check the route's allowed addresses and whether the service is listening.",
        ),
        "name_unresolved": (
            "The broker could not resolve the route's host name.",
            "Check the host name and the resolver's configuration.",
        ),
        "route_not_live": (
            "The broker received a connection request for a route without live access.",
            "Check the attempt's route sources and use live access if intended.",
        ),
        "route_not_served_here": (
            "The connection request reached the wrong side of the broker for this route.",
            "Check the route's credential configuration.",
        ),
    }
)

NOTES.update(
    {
        "capture_torn": (
            "The snapshot changed or failed partway through capture.",
            "Make capture stable for the whole call and retry at another cut.",
        ),
        "data_mount_writable": (
            "The run's user or another user can write to the data directory",
            "Mount the entry read-only or adjust the machine's file permissions.",
        ),
        "data_part_missing": (
            "The manifest declares a data entry without its matching `data/NAME/` directory or packaged data part",
            "Restore the matching data part or rebuild the component package.",
        ),
        "digest_invalid": (
            "",
            "Use sha256: followed by 64 lowercase hexadecimal digits.",
        ),
        "document_invalid": (
            "The document violates its format.",
            "Correct the value at the reported JSON pointer against the stated format version.",
        ),
        "key_unavailable": (
            "The environment variable for the requested key is missing or empty",
            "Supply the requested key through its environment variable and retry.",
        ),
        "known_bad_refused": (
            "The component's package digest is on the known-bad list",
            "Check the effect and remedy in the refusal. Use a corrected package",
        ),
        "object_digest_invalid": (
            "The object's bytes do not match its digest",
            "Send or import the exact bytes identified by the object digest.",
        ),
        "object_pointers_invalid": (
            "Object references do not agree with the message's object pointers and schema.",
            "Send object references at pointers that agree with the schema and the message contract.",
        ),
        "object_unavailable": (
            "The host cannot supply the bytes of an object it referenced",
            "Supply the object bytes and transfer them before referring to them.",
        ),
        "reference_oversized": (
            "The object reference exceeds the receiver's size limit",
            "Choose a referenced object within the receiver's negotiated bound.",
        ),
        "restore_changed_state": (
            "During restore, `restore()` changed the value or class of state, or the contents of a state file or directory, while a task was open or queued",
            "Keep state unchanged while a task is open or queued. Evolve it at a cut between tasks.",
        ),
        "scenario_invalid": (
            "The scenario does not conform to the supported scenario format.",
            "Correct the reported member or select the version that supports it.",
        ),
        "scenario_needs_development": (
            "The scenario names an external file, which only the development form supports",
            "Pack the scenario and its objects or use the original development directory.",
        ),
        "schema_file_name_invalid": (
            "The file name does not match the schema ID and version",
            "Use the path that matches the document's id and version.",
        ),
        "schema_incompatible": (
            "The ports use incompatible schemas",
            "Connect matching schemas or use a component that converts the value.",
        ),
        "schema_minor_invalid": (
            "The new minor version breaks compatibility. A minor version can only add optional fields, enum values or union variants (S3 3.5)",
            "Keep the change backward compatible, or publish it under a new major version.",
        ),
        "schema_name_clash": (
            "Two reachable Python declarations generate the same wire type name.",
            "Give each reachable type a distinct schema name.",
        ),
        "schema_unusable": (
            "A schema cannot be used to validate a value at that point.",
            "Install its supported document and check the selected type.",
        ),
        "schema_vector_failed": (
            "A schema test case returned a different result from the expected one",
            "Compare the value and expected result with the schema and update the incorrect one.",
        ),
        "snapshot_invalid": (
            "The host used `unchanged` outside a `captured` message",
            "Capture again from a compatible host and use the corresponding snapshot baseline.",
        ),
        "source_invalid": (
            "The source returned the wrong number of bytes for the object",
            "Recreate the object from the correct source and verify the length and digest.",
        ),
        "store_needs_recovery": (
            "The store requires SQLite recovery before it can be read.",
            "Recover the store with the release that wrote it, then retry.",
        ),
        "task_changed_state": (
            "Re-executing the task changed the restored value or class of state, or the contents of a state file or directory",
            "Move mutations past the final await or save their results explicitly before the next cut.",
        ),
        "timebase_range": (
            "The requested time cannot be represented on the current timebase.",
            "Choose a representable duration or adjust the tick precision.",
        ),
    }
)

NOTES.update(
    {
        "attachment_invalid": (
            "An attachment cannot be included under the export's filename and file-type rules.",
            "",
        ),
        "credential_grant_mismatch": (
            "The identity's declared use or scope differs from the component's need.",
            "",
        ),
        "experiment_export_unreadable": (
            "The experiment export could not be opened or validated.",
            "",
        ),
        "export_carriers_unreviewed": (
            "The protected export would carry plaintext packages, saved copies of run specs and change sets, attachments or source archives.",
            "",
        ),
        "export_incomplete": (
            "An inventory entry lacks required bytes or a usable image pull reference.",
            "",
        ),
        "install_failed": (
            "The installation could not stage or publish its updates.",
            "",
        ),
        "object_pointers_invalid": (
            "Object references do not agree with the message's object pointers and schema.",
            "Send object references at pointers that agree with the schema and the message contract.",
        ),
        "peer_refused": (
            "The peer refused the operation without giving a more specific code",
            "Read the peer's reason and follow the fix in its reply",
        ),
        "protection_required": (
            "Protected run data or stored host logs require an encrypted run export.",
            "",
        ),
        "route_limit": (
            "The source reached the route's request or byte quota.",
            "Reduce traffic or raise the applicable route limit before starting a new run.",
        ),
        "spec_unavailable": (
            "The named run spec cannot be made available to this run.",
            "",
        ),
        "store_invalid": (
            "The storage layout or one of its owned documents is invalid.",
            "",
        ),
        "task_handler_missing": (
            "The restored task has no matching asynchronous handler for its trigger",
            "Keep the handler under its recorded name and bind it to the original input or timer. You can also choose a checkpoint between tasks.",
        ),
        "task_tag_repeated": (
            "The mediator received a duplicate task and sequence pair.",
            "Use the SDK to allocate the sequence and issue each marked request once.",
        ),
        "tls_termination_failed": (
            "The client could not complete TLS with the mediator.",
            "Trust the attempt's CA and check the client TLS error before retrying.",
        ),
        "tunnel_early_data": (
            "The client sent tunnel data before CONNECT completed.",
            "Wait for the proxy's success response before starting TLS.",
        ),
        "component_ambiguous": (
            "The digest prefix matches several unnamed component packages.",
            "Choose a longer digest prefix from `awere list components`.",
        ),
        "data_ambiguous": (
            "The digest prefix matches several data trees.",
            "Choose a longer digest prefix from `awere list data`.",
        ),
        "data_unknown": (
            "No data tree matches the digest prefix.",
            "Choose a digest shown by `awere list data`.",
        ),
        "schema_unknown": (
            "No installed schema matches the selector.",
            "Choose an ID and version shown by `awere list schemas`.",
        ),
        "schema_ambiguous": (
            "Several installed schema versions have that id.",
            "Give the exact ID@VERSION from `awere list schemas`.",
        ),
        "source_unknown": (
            "No imported source matches the selector.",
            "Choose the id of an imported run from `awere list runs`.",
        ),
        "remove_in_use": (
            "An item still has dependants, or a run or source could not be checked.",
            "Check the dependants listed in the refusal. Open sealed sources with `--key ENV`.",
        ),
        "remove_failed": (
            "AWERE could not read or remove a selected file or directory.",
            "",
        ),
    }
)

NOTES.update(
    {
        "bad_escape": (
            "A request path or query has a malformed percent escape.",
            "Percent-encode the value using two hexadecimal digits for each escaped byte.",
        ),
        "dot_segment": (
            "The request path contains a dot or double-dot segment.",
            "Send the canonical endpoint path without dot segments.",
        ),
        "encoded_nul": (
            "The request path or query percent-encodes a null byte.",
            "Remove the null byte and encode the intended text.",
        ),
        "encoded_separator": (
            "The request path percent-encodes a slash or backslash.",
            "Use ordinary slash separators and a permitted encoding for each segment.",
        ),
        "network_condition": (
            "An unhandled mediated network condition escaped the SDK handler.",
            "Look up the underlying code in the failure diagnosis and the matching settlement before retrying.",
        ),
        "path_invalid": (
            "The HTTP target path is malformed or contains a fragment or backslash.",
            "Send an absolute path without a fragment or backslash.",
        ),
        "query_invalid": (
            "The HTTP query contains an empty item or name.",
            "Send a nonempty name for each query parameter.",
        ),
        "unplaceable": (
            "A key cannot be placed safely in its declared header or body field.",
            "Use a valid header value or choose distinct, nonoverlapping body pointers.",
        ),
    }
)

NOTES.update(
    {
        "answer_invalid": ("The reply does not answer the outstanding request", ""),
        "call_not_retried": (
            "AWERE could not retry the failed call automatically",
            "Check the reason in the failure record. Correct the cause and resume if the hold permits it, or restore or derive from a checkpoint",
        ),
        "call_retrying": (
            "AWERE is retrying the failed call within the retry limit",
            "",
        ),
        "catch_up_preconditions_failed": (
            "The recording lacks the messages needed for catch-up",
            "",
        ),
        "catch_up_unavailable": (
            "AWERE cannot catch up the failed component or retry its call automatically",
            "",
        ),
        "change_value_invalid": (
            "The injected value violates the receiving port's schema at the reported JSON pointer",
            "",
        ),
        "checkpoint_digest_mismatch": (
            "The checkpoint document's digest differs from the one in the run record",
            "Use an intact copy of the run",
        ),
        "checkpoint_invalid": ("AWERE cannot validate the checkpoint document", ""),
        "chunk_interleaved": (
            "A chunk for another object arrived before the current transfer finished",
            "",
        ),
        "chunk_offset_invalid": (
            "The chunk's offset differs from the number of bytes already received",
            "",
        ),
        "chunk_overrun": ("The chunks exceed the declared object size", ""),
        "chunk_size_invalid": ("The chunk exceeds the negotiated size limit", ""),
        "chunk_unsolicited": (
            "The peer sent a chunk for an object no `want` requested",
            "",
        ),
        "commands_unreadable": ("AWERE cannot read the commands file", ""),
        "component_class_not_found": (
            "The named module does not define the requested `sdk.Component` subclass",
            "",
        ),
        "component_exists": (
            "The project already has a module, class or configuration class with the proposed name",
            "",
        ),
        "component_name_reserved": (
            "The installed component name starts with the reserved segment `awere`",
            "Use a component name with a different first segment",
        ),
        "component_unknown": (
            "The index has no matching component name and version",
            "Install the component with `awere install DIR --component NAME` or choose a name and version from `awere list components`",
        ),
        "component_version_conflict": (
            "The installed component name and version already identify a different package",
            "Give the changed component a new version",
        ),
        "component_version_ambiguous": (
            "More than one version of the requested component is installed",
            "",
        ),
        "config_invalid": (
            "The instance's configuration violates the component's schema",
            "Correct the value at the reported JSON pointer using the manifest's configuration schema",
        ),
        "connection_invalid": (
            "The connection does not satisfy the declarations of the two ports",
            "Check the named endpoints, port directions and connection rules in the run spec",
        ),
        "credential_grant_missing": ("One or more credential needs lack a grant", ""),
        "data_binding_missing": (
            "A required bound data entry has no binding",
            "Bind the entry through `data_bindings` in the run spec",
        ),
        "data_binding_undeclared": (
            "The manifest has no bound data entry for this binding",
            "",
        ),
        "data_directory_empty": (
            "The data directory is empty",
            "Put the data in `data/NAME/` or remove the `sdk.Data` declaration",
        ),
        "data_directory_missing": (
            "The component declares a data entry whose directory is missing",
            "Create `data/NAME/` with the data or remove the `sdk.Data` declaration",
        ),
        "data_modified": ("The contents of the installed data tree have changed", ""),
        "data_mount_digest_mismatch": (
            "The data directory's digest differs from the one in the run spec",
            "",
        ),
        "data_name_conflict": (
            "The data name already identifies another digest",
            "Choose another name or run `awere remove data NAME` first",
        ),
        "data_name_invalid": (
            "The supplied data name is invalid",
            "Use a name matching `[a-z][a-z0-9-]*`",
        ),
        "data_tree_invalid": ("AWERE could not export the data tree", ""),
        "duration_source_mismatch": (
            "The requested duration source differs from the one in the component manifest",
            "Remove `duration_source` from the instance or choose a component that declares the required source",
        ),
        "dynamic_instance_manager_unknown": (
            "The named manager is not an instance in the run",
            "",
        ),
        "dynamic_instance_managers_invalid": (
            "A dynamic group must have exactly one manager to order additions and removals and assign instance IDs consistently",
            "",
        ),
        "evidence_sequence": ("An evidence message arrived out of sequence", ""),
        "evidence_window_exceeded": (
            "The number of unacknowledged evidence messages exceeds the negotiated window",
            "",
        ),
        "experiment_lock_conflict": (
            "This thread holds a conflicting lock on the experiment",
            "",
        ),
        "export_key_missing": (
            "A member of the export requires a key",
            "Supply the key with the option named in the refusal",
        ),
        "export_root_mismatch": (
            "The export's content root differs from the expected root",
            "Check the export and the source of the expected root. Do not use the export while they differ",
        ),
        "external_effects_unacknowledged": (
            "Requests on routes with `side_effects: true` followed the checkpoint. Continuing could repeat or lose an effect, including one whose outcome is uncertain (S7 7.13.5)",
            "Review the requests and acknowledge them with `--acknowledge-effects`. AWERE records the acknowledgement in the attempt",
        ),
        "features_unsupported": (
            "The lock requires features the host or framework lacks",
            "",
        ),
        "frame_kind_unknown": ("The frame starts with an unknown kind byte", ""),
        "frame_oversized": ("The incoming frame exceeds the size limit", ""),
        "host_mismatch": (
            "The host named in the lock differs from the one declared in the manifest",
            "",
        ),
        "image_not_found": (
            "The image store has no image with the requested digest",
            "",
        ),
        "image_store_unwritable": ("AWERE cannot write to the image store", ""),
        "image_without_sandbox": (
            "The component declares an image, but `debug` has no sandbox to run it in",
            "",
        ),
        "input_kind_mismatch": (
            "The attempt stored a different kind of input from the one requested",
            "",
        ),
        "input_too_large": ("The authored document exceeds the input size limit", ""),
        "install_outcome_unknown": (
            "AWERE could not confirm whether it published the staged objects",
            "",
        ),
        "instance_invalid": (
            "The host named a different instance from the one assigned to this connection",
            "",
        ),
        "isolation_below_minimum": (
            "The requested isolation is below the component's declared minimum",
            "Run the component at its minimum isolation level or above",
        ),
        "latency_param_unknown": (
            "The latency model does not declare this parameter",
            "Override only parameters listed in the model's manifest",
        ),
        "mediator_lost": (
            "The mediator exited while requests were in flight. Its sockets are gone, so the hold cannot be resumed",
            "Restore or derive from a checkpoint",
        ),
        "message_kind_unknown": ("The peer sent an unknown message kind", ""),
        "network_binding_invalid": (
            "The binding refers to a route outside the component's list of named routes",
            "",
        ),
        "network_on_real_component": (
            "A component with `driving: real` has no advance execution to which AWERE can attribute a request",
            "Omit `network` for this component",
        ),
        "network_protocol_unsupported": (
            "The network package port uses an unsupported protocol",
            "Route a port that uses HTTP",
        ),
        "network_restore_ambiguous": (
            "An open task made network calls while another task or handler ran in the same component call. AWERE cannot tell which replies belong to the task",
            "",
        ),
        "object_reference_invalid": (
            "The supplied value is not an object reference",
            "",
        ),
        "option_invalid": (
            "A route option is missing a name or value, or a probe acceptance is malformed",
            "Use `ROUTE=VALUE` for routes or copy the probe id from `awere containment check`",
        ),
        "output_directory_refused": (
            "AWERE refused to capture the output directory, so the run has no stored tree for it",
            "Check the capture refusal in the run record and correct its cause before running again",
        ),
        "output_directory_unknown": (
            "No instance captured the requested output directory when it ended",
            "",
        ),
        "output_port_invalid": (
            "The component sent a message on an undeclared output port",
            "",
        ),
        "output_schema_invalid": (
            "The output does not match the declared port schema",
            "",
        ),
        "package_not_ready": (
            "The package's readiness path did not return a 2xx response on the declared port before the timeout",
            "Check the standard error output and verify that `start` serves the readiness path. Increase the timeout if necessary",
        ),
        "package_not_stopped": (
            "A package process still ran after the wait for `SIGSTOP`",
            "Make sure the package's processes cannot resume one another",
        ),
        "placeholder_collision": (
            "A placeholder or prefix would expose a credential or substituted value",
            "",
        ),
        "placeholder_not_unique": ("Several identities share a fixed placeholder", ""),
        "project_option_unknown": (
            "The `[tool.awere-sdk]` table contains unknown keys",
            "Use only the keys listed in the refusal",
        ),
        "rebind_not_strict": (
            "The rebind would change the component identity, ports, schemas or scheduling declarations during a restore",
            "",
        ),
        "scenario_object_unavailable": (
            "A referenced scenario object cannot be read or verified",
            "Include the matching object in conformance-objects.tar",
        ),
        "recording_miss": (
            "The next recording entry did not match or the list ran out. The run stopped",
            "Read the failed entry in the run summary and choose a source with the intended requests in order",
        ),
        "release_component_unknown": (
            "The release has no component with the requested name",
            "",
        ),
        "reply_to_invalid": ("An output on a non-reply port includes `reply_to`", ""),
        "retries_exhausted": ("The call used up its automatic retries", ""),
        "route_address_refused": ("The route's host name or address is invalid", ""),
        "route_credential_positions_differ": (
            "The credential needs granted on one route specify different substitution positions",
            "Grant needs that share one position or declare one position for all of them",
        ),
        "route_max_body_invalid": (
            "The route's `max_body` exceeds the transport limit",
            "Reduce `max_body` to the maximum in the refusal or below",
        ),
        "route_policy_incomplete": (
            "A credentialed route omits a required policy list",
            "Supply every policy list. Use `[]` where nothing passes",
        ),
        "route_time_unprovable": (
            "A measured component uses a route with a declared duration. The component keeps running during the request",
            "Use measured time for the route or a component with declared durations",
        ),
        "run_ambiguous": ("The selector matches several runs", ""),
        "run_name_invalid": ("The proposed run name is invalid", ""),
        "run_not_resumable": (
            "The attempt is neither paused nor held",
            "Check the attempt's status. Only a paused attempt or a resumable hold accepts `resume`",
        ),
        "same_instant_order_instance_unknown": (
            "The same-instant order names an instance outside the run",
            "",
        ),
        "scenario_ambiguous": ("Two scenarios exercise the same component class", ""),
        "scenario_is_run_spec": (
            "The suite expects a scenario and received a run spec",
            'Write a scenario that names the run spec and check that file. For example, `{"format": "awere.conformance-scenario", "version": 1, "run_spec": "study.json", "deterministic": false}`',
        ),
        "schema_namespace_mismatch": (
            "The Python schema namespace differs from the release name",
            'Call `sdk.namespace("publisher.project")` in the package\'s `__init__.py` using the release name',
        ),
        "schema_outside_schemas_module": (
            "The project's schemas module does not bind a schema used by a component",
            "Define the schema in the project's `schemas.py` or import it there",
        ),
        "schemas_module_missing": (
            "The project's schemas module is missing",
            "Create `src/PACKAGE/schemas.py`",
        ),
        "seed_ignored": (
            "The run spec sets `options.seed`, which would override `--seed`",
            "Leave out `--seed`, or remove `options.seed` from the run spec",
        ),
        "source_conflict": (
            "The experiment already holds another export of this run or another file for the same checkpoint",
            "Preview with `awere remove source RUN`, then repeat with `--confirm` before importing the replacement",
        ),
        "source_export_root_mismatch": (
            "The source export's content root differs from the one in the derived run's origin",
            "",
        ),
        "source_identity_mismatch": (
            "The imported source does not match its recorded identity",
            "Preview with `awere remove source RUN`, then repeat with `--confirm` before importing the replacement",
        ),
        "source_not_found": (
            "A source run in the lineage is missing from this experiment",
            "",
        ),
        "source_publish_failed": ("AWERE could not publish the imported file", ""),
        "source_renamed": (
            "The file name identifies a different run from the contents",
            "Preview with `awere remove source RUN`, repeat with `--confirm`, then import the correct export",
        ),
        "source_unreadable": (
            "The experiment contains a source run that AWERE cannot read",
            "",
        ),
        "spec_not_found": (
            "The experiment has no saved copy with this name",
            "Check `awere list specs` or `awere list changes`. Prefix a file path with `./`",
        ),
        "store_inconsistent": ("Garbage collection found an inconsistent store", ""),
        "store_unreadable": ("AWERE cannot open the working store", ""),
        "substitution_on_wildcard": (
            "The client chooses destinations under `*`. A substitution would send their responses to the credential process",
            "Give the destination its own named route and put the substitutions there",
        ),
        "substitution_key_changed": (
            "The supplied key would generate different placeholders for previously recorded values",
            "Supply the original key. If it is lost, only recorded routes remain available",
        ),
        "substitution_key_missing": (
            "A route that can go live needs a key to derive placeholders",
            "Supply the key with `--credential ID=ENV`. Recorded routes work without it",
        ),
        "substitution_key_short": (
            "The substitution key is shorter than 32 bytes in UTF-8",
            "Supply at least 32 bytes through `--credential ID=ENV`",
        ),
        "template_component_fixed": (
            "The selected template already defines its component names",
            "",
        ),
        "timebase_overflow": (
            "A logical duration exceeds the range of the selected timebase",
            "",
        ),
        "views_invalid": ("The requested views setting is invalid", ""),
        "views_unreadable": ("AWERE could not read the run's view files", ""),
    }
)

VALUES: dict[str, str] = {
    "COMPONENT_PATH": "the component directory",
    "DIGEST": "the digest",
    "DIRECTORY": "the directory",
    "FEATURE": "the required feature",
    "INSTANCE": "the instance",
    "PACKAGE_DIGEST": "the requested package digest",
    "PATH": "the path",
    "PUBLISHER": "the publisher name",
    "SOURCE": "the source",
    "WANTED": "one of the values listed in the refusal",
}

PROTOCOL_FIX = (
    "Correct the host's message or framing against S5 before running it again."
)

# For codes with several runtime diagnoses, list each remedy once with the
# causes it addresses. A complete entry here replaces the raw message templates.
CASES: dict[str, dict[str, list[str]]] = {
    "attempt_running": {
        "Stop the running attempt first": [
            "An earlier attempt still owns the run store",
            "You asked to restore a checkpoint while the earlier attempt was still running. Two continuations would compete (S7 7.3.4)",
            "Garbage collection cannot run while an attempt is using the store",
        ]
    },
    "attempt_unknown": {
        "Choose one of the recorded attempts listed in the refusal": [
            "The run has no attempt with that number"
        ],
        "Choose a run with a recorded attempt": ["The run has no recorded attempts"],
    },
    "awere_document_unsupported": {
        "Read the standard error output and check that `awere` and `awere-sdk` have the same version": [
            "The command exited without writing a JSON document"
        ],
        "Install the version of `awere` that matches `awere-sdk`": [
            "The document has no `version` member",
            "The SDK does not recognize the document's format",
            "The document does not match the SDK class for its format",
            "The command returned an invalid release digest",
        ],
    },
    "awere_not_found": {
        "Install `awere` with `uv add awere` or activate its environment. Specify the executable with `--awere CMD` on the command line or `awere=` in Python": [
            "No `awere` executable is available beside the interpreter or on `PATH`",
            "The executable cannot be run",
        ],
        'Supply a command such as `[sys.executable, "-m", "awere"]`': [
            "The command given in Python is empty"
        ],
    },
    "awere_version_unsupported": {
        "Install matching versions of `awere` and `awere-sdk` in the active environment": [
            "`awere --version` did not print `awere` followed by a version",
            "The versions of `awere` and `awere-sdk` differ",
        ]
    },
    "bounds_exceeded": {
        PROTOCOL_FIX: [
            "An `offer` or `want` lists too many object digests",
            "The number of requests or the number of request IDs in `wake_on` exceeds `max_requests`",
            "The host sets too many timers or cancels too many in one message",
        ]
    },
    "bundle_entry_invalid": {
        "Repack with only regular files and nonempty directories under safe relative paths. Use mode `0755` for directories and `0755` or `0644` for files": [
            "A tar entry is sparse or has a negative size",
            "A directory is empty",
            "A file or directory has the wrong mode",
            "A path occurs twice or names both a file and a directory",
            "An entry is a link or a special file",
            "A path contains a name outside UTF-8",
        ]
    },
    "bundle_unreadable": {
        "Rebuild the bundle from the component sources and reinstall it": [
            "The bundle cannot be read as a tar file",
            "An entry is unreadable or truncated",
            "A file changed during the read",
        ]
    },
    "capture_failed": {
        "Check the storage error in the refusal before retrying the checkpoint": [
            "AWERE could not store a snapshot directory"
        ],
        "Resume to retry the checkpoint or restore an earlier checkpoint": [
            "A component failed during capture"
        ],
    },
    "change_invalid": {
        "Give a time in seconds within that range": [
            "The change time falls outside the run's tick range"
        ],
        "Give seconds as an integer, a `Fraction` or text of the form `n` or `n/d`": [
            "The change time has an invalid format"
        ],
        "Use `Rebind`, `SetConfig`, `Inject`, `ReplacePending` or `Settings`": [
            "The change set contains an unsupported change"
        ],
    },
    "checkpoint_ambiguous": {
        "Use `awere read checkpoints` to find the content digest of the one you want and open it by digest": [
            "Several checkpoints in the run have the same name"
        ]
    },
    "checkpoint_file_already_exported": {
        "Copy the existing file": [
            "The experiment already holds this checkpoint as a file",
            "The source is itself a checkpoint file",
        ]
    },
    "checkpoint_file_unreadable": {
        "Check the file and supply its key with `--key` if it is encrypted": [
            "AWERE cannot open the checkpoint file"
        ]
    },
    "checkpoint_integrity_invalid": {
        "Derive from another checkpoint or an intact copy of this one": [
            "While deriving a run, AWERE found a missing checkpoint object or a digest mismatch"
        ],
        "Restore from another checkpoint or an intact copy of this one": [
            "While restoring a run, AWERE found a checkpoint object with the wrong digest"
        ],
    },
    "checkpoint_required": {
        "Use `awere read checkpoints` and give `CHECKPOINT` after `RUN`": [
            "The run is a working store or run export and no checkpoint was selected"
        ]
    },
    "checkpoint_unknown": {
        "Choose one listed by `awere read checkpoints`": [
            "The run has no published checkpoint with this name or digest"
        ],
        "Give the name or digest recorded in the file, or omit the checkpoint selector": [
            "The checkpoint file holds a different checkpoint"
        ],
    },
    "chunk_invalid": {
        "Correct the chunk sizes and terminators or send `Content-Length`": [
            "An HTTP body has invalid chunk framing"
        ],
        "Send a 32-byte digest, an 8-byte offset and at least one data byte": [
            "An object chunk in the host protocol lacks its digest, offset or data"
        ],
    },
    "component_declaration_invalid": {
        "Rename one or pack each separately with its own `-o DIR`": [
            "Two classes would have the same package name"
        ],
        "Supply the digest with `image` in `[tool.awere-sdk]` or with `--image`, or declare the image on the class": [
            "The project gives an image reference without a digest"
        ],
        "Declare the image in one place or make the declarations agree": [
            "The class and the project declare different images"
        ],
        "Correct the image declaration identified by the refusal": [
            "The supplied image is invalid"
        ],
        "Correct the declaration on the class named in the refusal": [
            "The SDK cannot pack the component's declarations"
        ],
    },
    "component_import_failed": {
        "Check imports and module names under `src/`": [
            "The SDK cannot find a module in the project"
        ],
        "Install the dependency in the environment that runs `awere-sdk`": [
            "The SDK cannot find a dependency"
        ],
        "Read the standard error output and correct the import that failed": [
            "The process that reads the project code exited with an error"
        ],
    },
    "component_not_found": {
        "Plan in an experiment directory whose pool holds the package": [
            "Planning a digest reference requires a component pool"
        ],
        "Install each missing version with `awere install PACKAGE -e DIR`": [
            "The experiment lacks a required component or network package",
            "A rebind needs the package of the version the instance currently runs",
        ],
        "Name a package directory or the digest of an installed package": [
            "The rebind destination has no readable `manifest.json`"
        ],
        "Install the package or name its directory": [
            "The destination digest is absent from the pool"
        ],
    },
    "component_schema_present": {
        "Move the schemas into a release with `awere-release.json`. Keep only `{id, version}` references in the component. For a check use `awere component check --schemas DIR`": [
            "A component package contains schema documents in its files or bundle"
        ]
    },
    "conformance_unusable": {
        "Bind only one of those needs": [
            "Several `--credential` bindings set the same credential identity"
        ],
        "Use `--pin ROUTE=ADDRESS:PORT` on a live route of a run-spec scenario, with a loopback address and unused port. Give `--test-ca` a PEM certificate file": [
            "The network test options cannot be used with this scenario"
        ],
        "Omit `--subject` or choose a scenario whose `run_spec` wires the instances": [
            "A package scenario already has a single subject"
        ],
        "Correct the input identified in the check's diagnosis": [
            "The check cannot use the supplied component or scenario"
        ],
    },
    "correlation_invalid": {
        PROTOCOL_FIX: [
            "A reply omits `re` or names a request that is no longer outstanding",
            "A message that cannot answer another message sets `re`",
            "A `want` answers no outstanding `offer`",
            "An `unavailable` names no outstanding `want` or names a digest outside that request",
            "A `captured_ok` names no outstanding `captured`",
            "A `receipt` names no outstanding `evidence`",
        ]
    },
    "credential_id_unknown": {
        "Declare the identity in the run spec's `credential_identities`": [
            "The binding names an unknown credential ID"
        ]
    },
    "credential_need_not_declared": {
        "Use `--credential NEED=ENV` with one of the needs listed in the refusal": [
            "A `--credential` binding names a need that none of the components under test declares"
        ],
        "Grant only declared needs on routed names, or ask the component's author to declare the need": [
            "A grant names an undeclared need or a network name the instance does not route"
        ],
    },
    "credential_on_package": {
        "Leave credentials and substitutions out of package routes": [
            "A route to a network package declares a credential or substitution"
        ]
    },
    "credential_on_wildcard": {
        "Give the destination its own route or omit the grant": [
            "Only the wildcard route reaches the name that needs the credential",
            "The grant would send a credential to a destination chosen by the client under `*`",
        ],
        "Ask the component's author to declare the credential on a specific name": [
            "The manifest declares a credential on `*`"
        ],
    },
    "credential_unavailable": {
        "Set the environment variable and pass `--credential ID=ENV`": [
            "A credential has no nonempty value for this invocation"
        ]
    },
    "credential_use_unsupported": {
        "Use `insecure_plaintext`": [
            "The credential identity or need declares an unsupported use"
        ]
    },
    "data_mount_special_file": {
        "Remove special files from the declared tree before packing": [
            "The data tree contains a socket, FIFO or device"
        ]
    },
    "data_mount_unsupported": {
        "Run at L2, declare a bound data entry or use a relative packaged data mount": [
            "An absolute mount requires a sandbox, which the selected launcher or isolation level lacks"
        ],
        "Keep the package's and the experimenter's mounts apart": [
            "Two mounts overlap"
        ],
        "Choose a path that the image does not hold as a link or a file": [
            "The launcher cannot create the mount"
        ],
    },
    "data_name_unknown": {
        "Choose a name from `awere list data` or install the tree with `awere install --data DIR --name NAME`": [
            "No installed data tree has the requested name"
        ]
    },
    "data_part_empty": {
        "Add at least one file and repack": [
            "The declared data directory contains no files"
        ]
    },
    "data_part_undeclared": {
        "Remove the entry from `data/` and supply its directory through `data_bindings`": [
            "A package supplies files for a required bound entry"
        ],
        "Declare the entry or remove its data part and repack": [
            "A data part has no corresponding manifest declaration"
        ],
    },
    "data_unavailable": {
        "Install the directory with `awere install --data DIR`": [
            "The data digest is absent from the experiment's pool"
        ],
        "Set `TMPDIR` to a directory you own and only you can write. Protect every directory above it too (a sticky directory such as `/tmp` is accepted)": [
            "Other users can change the named directory, so it cannot protect a private copy of installed data"
        ],
        "Check free space and permissions in the run directory": [
            "The attempt's directories could not be created",
            "A data part could not be mounted",
            "The attempt's CA certificate could not be written",
        ],
        "Check space and permissions and make sure no restored directory occupies its path": [
            "A placeholder file could not be written"
        ],
        "Give the run read access to the data": ["The data cannot be read"],
        "Name a directory containing only the data": [
            "The path is the host root or is not a directory"
        ],
    },
    "declarations_invalid": {
        "Rebuild the component or correct the manifest so the declarations agree": [
            "The host's declarations differ from the manifest"
        ]
    },
    "destination_inside_source": {
        "Write the package outside its source directory": [
            "The package destination is in the source directory"
        ],
        "Write the release outside `src/` and `data/`. The default is `build/`": [
            "The release destination overlaps the project sources"
        ],
    },
    "destination_not_empty": {
        "Name a new or empty directory": [
            "The destination already contains files",
            "The destination is a link or a file",
        ],
        "Choose a new output directory or move the existing directory aside. A `build/` copied with its project can be deleted": [
            "The SDK cannot identify the destination as a previous build or abandoned staging directory"
        ],
        "Move the module aside and run `awere-sdk schema sync` again": [
            "Another module occupies the path for a generated schema"
        ],
    },
    "digest_mismatch": {
        "Use the exact package named by the lock or plan the run again": [
            "The package digest differs from the expected digest"
        ]
    },
    "directory_capture_refused": {
        "Keep credential values out of persisted files and names": [
            "A file or a file name in a snapshot directory contains a granted credential"
        ],
        "Keep only regular files, directories and links in `keep`": [
            "A directory in `keep` cannot be copied"
        ],
        "Place it under a declared absolute read-write mount": [
            "A snapshot directory lies outside the absolute read-write data mounts"
        ],
        "Correct the entry identified in the refusal before retrying capture": [
            "A tree entry cannot be captured"
        ],
    },
    "directory_restore_refused": {
        "Derive with a component that declares the directory": [
            "The manifest no longer declares a snapshot directory present in the checkpoint"
        ],
        "Use a checkpoint with a smaller tree": [
            "The stored tree exceeds the entry limit"
        ],
        "Check the path and tree error in the refusal and use an intact checkpoint": [
            "AWERE cannot restore an entry in the snapshot tree"
        ],
    },
    "dynamic_instance_name_taken": {
        "Rename the group or the instance": [
            "A group and a static instance have the same name"
        ],
        "Rename the existing instance": [
            "An existing name would collide with a new instance generated by the group"
        ],
    },
    "engineering_invalid": {
        "Write the duration in seconds as `n` or `n/d`": [
            "`delta_min` is not a duration"
        ],
        "Use `threshold` with a `delta_min` or `never` without one": [
            "The eager-advance policy is unknown or inconsistent with `delta_min`"
        ],
        "Give a positive number of workers": ["The worker count is invalid"],
    },
    "entry_invalid": {
        "Name a module under `src/`. Packages installed in the environment are outside the bundle": [
            "The module is outside the project's source tree"
        ],
        "Write `module.path:ClassName` with the module relative to `src/`": [
            "The entry lacks a module or class name"
        ],
    },
    "envelope_invalid": {
        PROTOCOL_FIX: [
            "The message is not a JSON object",
            "The message has missing or extra members",
        ]
    },
    "evaluator_in_run": {
        "Remove the evaluator from the run spec and run it on the export": [
            "The run spec includes an evaluator in the causal schedule (S2 2.2, S8)"
        ]
    },
    "experiment_changed": {
        "Export again while the store is stable or has a running writer": [
            "The store changed repeatedly during export"
        ],
        "Run the command again against the current experiment": [
            "The experiment changed while AWERE was publishing staged objects"
        ],
    },
    "experiment_exists": {
        "Initialize a new directory": [
            "The destination already holds an experiment or other files"
        ]
    },
    "experiment_index_invalid": {
        "Restore `index.json` from version control or a backup": [
            "AWERE cannot read the experiment index"
        ]
    },
    "experiment_invalid": {
        "Check the experiment directory permissions": [
            "AWERE cannot locate the experiment root or its `.awere` directory"
        ],
        "Run `awere init` in the experiment directory": ["The descriptor is missing"],
        "Restore it from version control or delete it and run `awere init`": [
            "The descriptor cannot be read"
        ],
        "Replace it with a directory or remove the entry. For `.awere`, move the entry aside and run `awere init`": [
            "An entry that should be a directory is a file or link"
        ],
    },
    "experiment_not_found": {
        "Give `-e DIR` or run inside an experiment directory. Create one with `awere init DIR`": [
            "The directory has no experiment descriptor"
        ],
        "Supply the experiment or plan a run-spec file": [
            "Planning a saved run spec by name requires an experiment"
        ],
    },
    "export_failed": {
        "Correct the reported error and export again": [
            "AWERE could not write the export"
        ]
    },
    "feature_unsupported": {
        PROTOCOL_FIX: [
            "The message or one of its fields uses a feature that was not negotiated"
        ]
    },
    "file_unknown": {
        "Import a run export or checkpoint file, or install the packed release that provides the schema": [
            "AWERE cannot identify the file to import"
        ],
        "Pass a working store, a run export or a checkpoint file written by this release": [
            "The file cannot be opened as a run or checkpoint"
        ],
    },
    "hold_not_resumable": {
        "Restore from a checkpoint or derive a run": [
            "The hold expired or the attempt ended"
        ],
        "Inspect the failure and use a suitable checkpoint or start a fresh run": [
            "The component did not declare determinism or has no automatic catch-up path",
            "The lock grants unmediated external access or an external effect has an uncertain outcome on a route with possible side effects",
            "A required snapshot is missing, unavailable or refused",
            "Catch-up lacks full messages or sufficient recording fidelity, fails or diverges from the journal",
            "The mediator was lost or a network package failed to start",
            "The attempt stopped on a validity failure",
        ],
    },
    "host_program_missing": {
        "Declare `host` in the component's manifest and plan again": [
            "The launch spec names no host program"
        ],
        "Put the program at that path in `bundle/` or correct `host`. Pack and plan again": [
            "The manifest's `host` path does not lead to a regular file"
        ],
    },
    "host_program_not_executable": {
        "Make the program executable with `chmod +x`, then pack and plan again": [
            "The host program lacks execute permission for the current user"
        ]
    },
    "host_program_outside": {
        "Use a path relative to `bundle/` that stays inside it, including when resolving links and `..`": [
            "The host path is outside the bundle",
            "A link or path segment resolves outside the bundle",
        ]
    },
    "id_order_invalid": {
        PROTOCOL_FIX: [
            "The message ID is not a positive integer",
            "The ID does not exceed the previous one",
        ]
    },
    "image_digest_invalid": {
        "Give one platform's manifest digest as `@sha256:` followed by 64 lowercase hexadecimal digits": [
            "The digest is missing or malformed"
        ],
        "Use `[HOST/]NAME[:TAG]@sha256:<hex>` with a lowercase repository name": [
            "The registry host or repository name is invalid"
        ],
    },
    "image_digest_mismatch": {
        "Fetch the image again and use it only if the digests match": [
            "A blob's size or digest differs from its descriptor",
            "The configuration digest differs from its descriptor",
            "A decompressed layer differs from the configuration's `diff_id`",
        ],
        "Check the digest and fetch the image again": [
            "The manifest's digest differs from the requested digest"
        ],
        "Discard the response and retry with a trusted source": [
            "The registry returned a blob with the wrong digest or more bytes than declared"
        ],
        "Remove it with `awere remove image DIGEST` and fetch it again": [
            "The stored manifest no longer matches its digest"
        ],
    },
    "image_environment_unsupported": {
        "Put plain exports in `%environment` and rebuild, or pass `--env KEY=VALUE`. To skip the scripts use `--no-image-environment` with `--env`": [
            "The image uses a script other than Docker ENV, `%environment` or an Apptainer runtime script",
            "An environment line is not a supported plain export",
        ]
    },
    "image_index_digest": {
        "Select one with `--digest sha256:<hex>`": [
            "The file contains images for several platforms"
        ],
        "Use the digest of one platform's manifest listed in the refusal": [
            "The digest names a multi-platform index"
        ],
    },
    "image_install_required": {
        "Run the indicated `awere install REFERENCE` command and try again": [
            "An imported setup needs an image that is missing from the store"
        ],
    },
    "image_layer_malformed": {
        "Use a well-formed tar container": [
            "A header has an invalid checksum, negative value or malformed octal number",
            "A pax record lacks a length or `=`, has the wrong length or gives a nonnumeric size",
            "An extended header exceeds the size limit",
            "A non-file entry declares a size",
        ],
        "Use a complete image": [
            "The container ends inside a member",
            "The compressed stream ends early or fails to decompress",
        ],
        "Use an image whose layers hold plain files, directories and links": [
            "The layer contains a sparse file, a multi-volume entry or another unsupported entry type"
        ],
        "Use a well-formed image": [
            "An entry name or path segment is too long, or the path is too deep",
            "A whiteout lacks a name",
            "A symbolic link has an empty or overlong target, or the target contains NUL",
        ],
    },
    "image_layer_unsafe": {
        "Check the image store path": ["The cleanup path is outside the image store"],
        "Discard the image": [
            "A layer tries to write outside its root or create a path to elevated privileges"
        ],
    },
    "image_manifest_invalid": {
        "Use a well-formed image": [
            "The document is too large or is not a JSON object",
            "A descriptor exceeds the size limit",
            "A descriptor is not an object or lacks a media type, SHA-256 digest or size",
            "`layers` is missing, empty, too long or not a list",
            "The number of entries in `rootfs.diff_ids` differs from the number of layers",
        ]
    },
    "image_source_invalid": {
        "Use a complete SIF 01 image with one primary Squashfs system partition": [
            "The SIF image cannot be read"
        ],
        "Give a complete image layout": [
            "A blob named by a descriptor is missing from the file"
        ],
        "Give a SIF image, OCI image layout (directory or tar) or `docker save` container": [
            "AWERE cannot read the image file"
        ],
    },
    "image_too_large": {
        "Raise `--max-size BYTES` only for a trusted image": [
            "The Squashfs output exceeds the import limit",
            "The compressed or decompressed layers exceed the size limit",
        ],
        "Use a smaller image": ["The layers contain too many entries"],
    },
    "image_unavailable": {
        "Save the image with `docker save` or copy it to an OCI layout with `skopeo copy`, then run `awere install FILE`. Use this method for registries that require login": [
            "AWERE cannot fetch the image from the registry"
        ],
        "Build an image, set `image` in the component and pack it again": [
            "L2 needs an image and the component declares none"
        ],
        "Add it with `awere install FILE`": [
            "The image is missing from the store or its unpacked root is missing"
        ],
        "Use a Linux image for the host architecture": [
            "The operating system or architecture does not match the host"
        ],
    },
    "image_unsupported": {
        "Use an unencrypted SIF with one primary Squashfs system partition and put squashfs-tools 4.5.1 or later on `PATH`": [
            "The SIF image cannot be converted"
        ],
        "Use an image with gzip layers": ["A zstd layer needs Python 3.14"],
        "Use a Linux image": ["The image targets another operating system"],
        "Use tar, tar+gzip or tar+zstd layers": [
            "A layer has an unsupported media type"
        ],
        "Use an OCI image configuration": [
            "The configuration has an unsupported media type"
        ],
        "Use an OCI or Docker v2 image manifest": [
            "The manifest has an unsupported media type or schema version"
        ],
    },
    "injection_after_end": {
        "Give each injection a time before the end tick or move the logical end": [
            "After rounding and sampling, an input falls at or after the logical end"
        ]
    },
    "injection_invalid": {
        "Choose an instance of the run": ["The target instance is absent from the run"],
        "Inject into an input port declared in the manifest": [
            "The target port does not accept input"
        ],
        "Change the value to match the port schema": [
            "The value does not conform to the port schema"
        ],
        "Inject plain data or send the objects from a component on a port whose schema declares them": [
            "The value contains an object reference that cannot identify an object of this run (S5 5.7.2)"
        ],
    },
    "instance_unknown": {
        "Choose a component recorded in the checkpoint": [
            "The checkpoint has no such instance"
        ],
        "Choose an instance listed in the run's lock": [
            "The lock has no such instance"
        ],
    },
    "isolation_unavailable": {
        "Choose a supported level. This implementation provides `debug` and L2": [
            "The requested isolation level is unavailable"
        ],
        "Choose one of the backends listed in the refusal": [
            "The backend name is unknown"
        ],
        "Check each backend's reason with `awere containment check` and correct the reported problem": [
            "No backend can provide L2 here",
            "The selected backend cannot start the sandbox",
        ],
    },
    "json_invalid": {
        "Send a complete document that conforms to the AWERE JSON profile": [
            "The message contains invalid JSON or a value outside the AWERE JSON profile"
        ],
        "Reduce the nesting depth": ["A value is nested too deeply"],
    },
    "latency_model_unknown": {
        "Select it in `network.packages`": [
            "The latency model names a network package that was not selected"
        ],
        "Choose a package that declares `duration` in its manifest": [
            "The selected package declares no duration interface"
        ],
    },
    "launcher_unsupported": {
        "Use launcher kind `local`": [
            "The local launcher cannot run the requested launcher kind"
        ]
    },
    "manifest_invalid": {
        "Check that `manifest.json` is readable and contains a JSON object": [
            "AWERE cannot read the component manifest"
        ],
        "Use a manifest version this release reads": [
            "The manifest version is unsupported"
        ],
        "Correct the network package manifest": [
            "A network package has an invalid manifest"
        ],
        "Correct the reported field and repack the component": [
            "A component declaration violates the manifest format"
        ],
    },
    "message_direction_invalid": {
        PROTOCOL_FIX: [
            "The first frame is not a message or the first message is not `hello`",
            "The peer sent an unexpected message or used the wrong direction",
        ]
    },
    "message_order_invalid": {
        PROTOCOL_FIX: [
            "Credentials arrived more than once or out of sequence after `welcome`",
            "The message is invalid in the current protocol state",
        ]
    },
    "message_scope_invalid": {
        PROTOCOL_FIX: [
            "A connection-level message names an instance",
            "A component-level message omits its instance or names the wrong one",
            "The message must carry `instance` exactly when it carries `re`",
        ]
    },
    "network_name_claimed_twice": {
        "Rename one of them": [
            "A network package has the same name as an instance or group"
        ],
        "Let one package claim the name or narrow `names`": [
            "Two packages claim the same network name",
            "A package claims a name whose route leads elsewhere",
        ],
    },
    "network_name_undeclared": {
        "Choose a declared name or ask the component's author to declare it": [
            "The component's manifest omits the requested name"
        ],
        "Bind only entries with `bound: true`": [
            "The binding names a network entry that is not bound"
        ],
        "List only names that the package serves": [
            "The package does not declare that it serves the name"
        ],
        "List only names the package declares in `network`": [
            "The package does not declare that it reaches the name"
        ],
    },
    "network_need_unrouted": {
        "Add the package to `network.packages` or change the target": [
            "A route targets a package the run does not select"
        ],
        "Add the route to the run's network or remove the name from the list": [
            "A component or package lists a network name without a matching route"
        ],
        "Add a route for the name with the package as its target": [
            "A package claims a name without a route that sets its timing"
        ],
    },
    "object_unknown": {
        "Use the digest of an object from this run, for example one in `OutputRecord.objects`. For a checkpoint entry use `components.<instance>.entries.<entry>.digest` from `awere read checkpoints RUN CKPT --json`": [
            "The run has no readable object with this digest"
        ]
    },
    "output_exists": {
        "Choose a new file name": ["The destination file already exists"]
    },
    "output_invalid": {
        "Choose a writable destination": [
            "The destination or its parent is on a read-only filesystem"
        ],
        "Place them on the same filesystem": [
            "The destination and staging directory are on different filesystems"
        ],
        "Choose a file in an existing directory": [
            "The destination's parent is not a directory"
        ],
        "Check the input container and destination directory permissions and retry": [
            "AWERE cannot write the output"
        ],
        "Initialize a new directory or a real empty directory": [
            "The target is a link"
        ],
    },
    "output_objects_invalid": {
        PROTOCOL_FIX: [
            "An output contains an invalid object reference",
            "The listed object pointers differ from those found with the port schema",
            "The output lists an object but the port schema has no root and declares none",
        ]
    },
    "output_receiver_not_allowed": {
        "Choose an allowed receiver or change the directed-output declaration": [
            "An output names a receiver that the port does not allow"
        ]
    },
    "output_unwritable": {
        "Choose a writable location": [
            "AWERE cannot write the lock or object to the destination"
        ]
    },
    "package_entry_unknown": {
        "Keep one directory per entry in `data/`, named after the entry (`[a-z][a-z0-9-]*`)": [
            "A data entry is not a directory or has an invalid name"
        ],
        "Keep only the manifest, bundle, data, scenario and scenario objects, then repack": [
            "A development directory contains an unexpected entry"
        ],
        "Keep only package files and the declared data parts under `data/`": [
            "A packed component contains an unexpected entry"
        ],
    },
    "package_invalid": {
        "Name a directory with `manifest.json` and the expected bundle": [
            "The path is empty or does not identify a package directory"
        ],
        "Restore the original files or repack from the development directory": [
            "A required package file is missing, a link or the wrong type"
        ],
        "Supply exactly one of `bundle.tar` and `bundle.tar.gz`": [
            "The package has both bundle formats or neither"
        ],
        "Keep one part for each data entry": ["A data entry has two parts"],
        "Restore `conformance.json` or remove the accompanying `conformance-objects/` or `conformance-objects.tar`": [
            "Scenario objects have no scenario"
        ],
        "Give `awere component pack` a development directory with `manifest.json` and a real `bundle/` directory. Create one with `awere component init DIR`": [
            "Packing received a finished package or an invalid source directory"
        ],
        "Name the package directory written by `awere component pack`": [
            "The directory is not a network package"
        ],
    },
    "package_modified": {
        "Remove the modified copy and reinstall the exact package with `awere install PACKAGE -e DIR`": [
            "The installed package contents no longer match their digest"
        ],
        "Repair the component pool before retrying": [
            "AWERE cannot verify the component pool"
        ],
    },
    "package_not_installable": {
        "Download and unpack the release, compare its digest with `awere release check DIR`, then install the directory with `awere install DIR`": [
            "The source is a link"
        ],
        "Unpack the release, compare its digest with `awere release check DIR`, then install the directory with `awere install DIR`": [
            "The tar file holds a packed release"
        ],
        "Unpack the component package, then install the directory with `awere install DIR`": [
            "The tar file holds a component package"
        ],
        "Pack it with `awere component pack DIR -o OUT` and install the package": [
            "The source is a development directory"
        ],
        "Supply the directory or import a run with `awere import FILE`": [
            "The release or package path is not a directory"
        ],
        "Name the directory that holds the data": ["The data path is not a directory"],
        "Install a release or component package directory": [
            "The directory lacks both `awere-release.json` and `manifest.json`"
        ],
    },
    "export_too_large": {
        "Raise the limit with `--max-size BYTES` for trusted input": [
            "The decoded or materialized bytes exceed the load limit",
        ],
        "Use a smaller export or a reader with a larger limit": [
            "The export or one of its members exceeded another reader or writer limit",
        ],
    },
    "package_too_large": {
        "Raise the limit with `--max-size BYTES` for trusted input": [
            "The decoded package or tar stream exceeds its byte limit",
        ],
        "Reduce the number, depth or size of entries or use a reader with a larger limit": [
            "The tar contains too many entries or consecutive extensions",
            "An extension or the combined metadata exceeds the byte limit",
            "An entry's path is too deep",
        ],
    },
    "package_unreadable": {
        "Install the package again": ["The network package cannot be read"],
        "Repair the package directory": [
            "AWERE cannot read the component package or unpack its bundle"
        ],
    },
    "path_consent_required": {
        "Pass `--allow-path PATH` for each requested outside path you trust": [
            "An imported setup requests data paths outside the experiment"
        ],
    },
    "placeholder_variable_taken": {
        "Omit that variable from `launch.environment`": [
            "A credential placeholder reads a variable also set by the launch environment"
        ],
        "Choose another placeholder variable in the component": [
            "The variable is reserved for framework data or network handles"
        ],
    },
    "pool_write_failed": {
        "Check the experiment directory and try again": [
            "The package could not be copied into the component pool",
            "AWERE could not publish the run's staged packages",
        ]
    },
    "probe_failed": {
        "Check the reported cause. Use `--backend` to select another backend": [
            "The probes could not run"
        ],
        "Start the framework with a hard limit of at least 1 or unlimited. Set it in the parent, for example in `limits.conf` or with `LimitCORE=infinity` for a service": [
            "The process's hard `RLIMIT_CORE` is too low for the profile"
        ],
        "Start the framework with adequate hard limits": [
            "A hard resource limit is below the profile's requirement"
        ],
        "Repair the probe setup and run again": ["The probe suite is incomplete"],
        "Run `awere containment check` to see each probe. Use `--backend` to select another backend": [
            "One or more probes failed for this profile"
        ],
    },
    "project_name_invalid": {
        "Choose a valid Python identifier": ["The component name is invalid"],
        "Name the project with lower-case letters, digits, hyphens and underscores, starting with a letter": [
            "The project directory's name, with hyphens as underscores, is not a Python package name"
        ],
    },
    "project_not_found": {
        "Run inside an SDK project. Create one with `awere-sdk init PROJECT`": [
            "There is no `pyproject.toml` with `[tool.awere-sdk]` in this directory or its parents"
        ],
        "Check its permissions and TOML syntax": [
            "The SDK cannot read `pyproject.toml`"
        ],
        "Write the SDK settings under a `[tool.awere-sdk]` table": [
            "`[tool.awere-sdk]` is not a table"
        ],
        "Keep the code in `src/PACKAGE/`": ["The project has no `src/` directory"],
        "Set `package` in `[tool.awere-sdk]` to the Python package name": [
            "The SDK cannot infer a unique Python package under `src/`",
            "The declared package is not a valid Python package name",
        ],
        'Write an array under `[tool.awere-sdk]`, for example `components = ["module:Class"]`': [
            "The component list cannot be updated or is not a list of strings"
        ],
        'Write `image = "sha256:..."`': ["The image digest is not text"],
        'Write `image-reference = "docker.io/library/python:3.12-slim"`': [
            "The image reference is not text"
        ],
    },
    "protocol_versions_invalid": {
        "Give a nonempty range of nonnegative versions from `minor_min` through `minor_max`": [
            "The minor version range is negative or reversed"
        ],
        'Use the major version as the key, for example `"1"`': [
            "A key in `versions` is not a decimal major version"
        ],
    },
    "reference_invalid": {
        "Use an object reference that conforms to the document format": [
            "Two references give different sizes for the same object",
            "An empty object has the wrong digest",
            "The media type lacks the form `type/subtype`",
            "The size is negative",
        ]
    },
    "release_entry_unknown": {
        "Restore the release layout described in S2 2.3.1": [
            "The release contains an unexpected file, directory or schema path",
            "A schema or namespace directory is missing or has the wrong type",
            "A schema entry is not a regular JSON file",
        ],
        "Supply the matching schema or remove the misplaced vectors": [
            "A set of vectors has no matching schema document"
        ],
    },
    "release_index_mismatch": {
        "Rebuild the release with `awere release pack DIR -o OUT`": [
            "The index differs from the release contents"
        ],
        "Leave the input unchanged during packing": [
            "The release changed while being copied"
        ],
    },
    "release_invalid": {
        "Edit the release source and pack it again": [
            "The release being edited already has a published index"
        ],
        "Omit `--release-name`": ["`--schemas` already supplies the release name"],
        'Write `name = "publisher.project"` under `[tool.awere-sdk]`': [
            "The SDK project name is not a release name"
        ],
        "Name a separate output directory": ["The output overlaps the input"],
        "Check the output permissions or choose a new directory": [
            "AWERE could not publish the output"
        ],
        "Use a directory name with letters or digits": [
            "A directory name gives no schema ID segment"
        ],
        "Correct the reported name or directory in the release source": [
            "The component name or release directory is invalid"
        ],
        "Repair the release directory or name a writable output directory": [
            "AWERE cannot read the release or write its contents"
        ],
    },
    "release_name_reserved": {
        "Choose a different first segment for the release name": [
            "The release name starts with the reserved segment `awere`"
        ]
    },
    "release_version_invalid": {
        "Set `version` in `[tool.awere-sdk]` to `MAJOR.MINOR.PATCH` or pass `--release-version` when packing": [
            "The release version is missing or invalid"
        ]
    },
    "replay_diverged": {
        "Restore from a checkpoint with a rebind to a deterministic version, or derive a run": [
            "Re-execution differed from the journal and the component was flagged as nondeterministic"
        ]
    },
    "reply_connection_invalid": {
        "For each request connection, connect a distinct reply output on the replier to a reply input on the requester": [
            "A request connection lacks its reverse reply connection"
        ],
        "Remove the unmatched reverse connection": [
            "A reply connection has no corresponding request connection"
        ],
    },
    "request_id_invalid": {
        PROTOCOL_FIX: [
            "An output on a non-request port sets `request_id`",
            "Two outputs share a `request_id`",
        ]
    },
    "route_duration_invalid": {
        'Give exactly one of `duration`, `from: "package"` or `model`': [
            "The route declares no duration source or more than one"
        ],
        "Give the route a constant duration or a latency model": [
            "The route asks for a package duration but targets something else"
        ],
    },
    "route_pin_invalid": {
        "Pin a non-private route with a host name": [
            "The route is private or uses a wildcard or address key"
        ],
        "Choose a real target": ["The route cannot go live"],
        "Use a canonical address in `127.0.0.0/8` or `::1`": [
            "The address is not canonical loopback"
        ],
        "Choose a service port outside the run's listener ports": [
            "The port belongs to the proxy or a base listener"
        ],
    },
    "route_unknown": {
        "Choose a route listed in the run's lock": [
            "The lock has no route with this name"
        ]
    },
    "run_exists": {
        "Choose a new directory or use `restore` or `derive` with the existing run": [
            "The destination directory already holds a run"
        ],
        "Read or derive from it in place": [
            "The experiment already contains the run being imported"
        ],
    },
    "run_export_unreadable": {
        "Check the file and supply its key with `--key` if encrypted": [
            "AWERE cannot open the run export"
        ]
    },
    "run_id_invalid": {
        "Rerun the experiment with this release": [
            "AWERE did not issue the recorded run ID"
        ],
        "Pass `run_id`": ["The directory has no name from which to take the ID"],
        "Choose a run from `awere list`": ["The requested run ID is invalid"],
    },
    "run_invalid": {
        "Name the directory given to `start`": [
            "An export needs a working run directory"
        ],
        "Name the run directory or, for a command that accepts one, a run export": [
            "The directory holds no working store"
        ],
    },
    "run_not_running": {
        "Resume the hold before asking to pause": ["The attempt is on hold"],
        "Wait until the attempt is running": [
            "The attempt is in another state that cannot be paused"
        ],
    },
    "run_renamed": {
        "Rename the directory back to the recorded ID": [
            "The run directory's name differs from the recorded run ID"
        ]
    },
    "run_unknown": {
        "Omit `run_id` or give the ID of the run it holds": [
            "The checkpoint file, directory or export holds a different run"
        ],
        "Choose a run from `awere list` or import it with `awere import FILE -e DIR`": [
            "The experiment has no run with the requested ID"
        ],
    },
    "sandbox_not_started": {
        "Read the launch error and check the sandbox backend": [
            "The sandbox did not hand over its listeners"
        ],
        "Run `awere containment check` and check the available limits": [
            "The backend could not apply the host's limits"
        ],
        "Read the package's standard error output": [
            "The network package did not hand over its sockets"
        ],
        "Check the launch error or select another backend with `--backend`": [
            "The selected backend could not launch the sandbox"
        ],
    },
    "sandbox_required": {
        "Pass `--allow-no-sandbox` for this invocation if you trust the code": [
            "The imported setup can read and change your files and access the network as you"
        ],
    },
    "scenario_injection_object": {
        "Correct the value in `conformance.py`. Send the object in a request or leave it out": [
            "A scenario injection contains an SDK object"
        ]
    },
    "scenario_missing": {
        "Add an `sdk.Scenario` for the component to `conformance.py`": [
            "The project has no `conformance.py`",
            "The file does not define a scenario for the selected class",
        ]
    },
    "scenario_package_invalid": {
        "Name a package or development directory in `package`": [
            "The scenario omits `package` and its directory cannot supply the component"
        ],
        "Check `manifest.json` in the directory named by `package`": [
            "The package manifest is unreadable or is not a JSON object"
        ],
        "Repair the package files identified in the refusal": [
            "AWERE cannot compute the package digest"
        ],
        "Remove the changed copy and reinstall the package": [
            "An installed package no longer matches its directory name"
        ],
        "Select the intended package or correct the scenario's digest": [
            "The digest in the scenario differs from the package digest"
        ],
    },
    "scenario_request_value_invalid": {
        "List exactly the references at positions where the port schema declares an object": [
            "The scenario's request lists the wrong object pointers"
        ],
        "Correct the scenario's value or objects to match the schema": [
            "The request value, including its objects, differs from the port schema"
        ],
    },
    "scenario_unreadable": {
        "Write the scenario as one JSON object": [
            "The scenario is invalid JSON or is not an object"
        ],
        "Make `conformance.json` a regular file": [
            "The package scenario cannot be read"
        ],
        "Name a scenario file or a package directory that holds one": [
            "The given scenario path cannot be read"
        ],
    },
    "scenario_value_invalid": {
        "Correct the value at the reported pointer in `conformance.py`": [
            "A request or injection does not match its schema"
        ],
        "Correct the value or the Python schema classes": [
            "The SDK cannot encode the supplied value"
        ],
        "Send the object in a request or omit it": ["An injection contains an object"],
    },
    "schema_conflict": {
        "Use one document for that ID and version. Publish a changed document under a new version, advancing the major version for a breaking change": [
            "Two documents claim the same schema ID and version",
            "Another import or a pool entry already supplies a different document",
            "A release and its components supply different copies of the schema",
        ],
        "Use the published built-in schema from the build that planned the run": [
            "A built-in schema has a different digest"
        ],
        "Install the release used to plan the run": [
            "The schema digest differs from the lock"
        ],
        "Ask the publisher for a new version. Remove the cached release only if it was wrong": [
            "The incoming schema differs from the cached copy"
        ],
        "Ask for a new version. Remove the generated module only if the previous document was wrong": [
            "The document used to generate an external module has changed"
        ],
        "Run `awere-sdk schema sync` to regenerate it": [
            "A generated Python module was edited"
        ],
    },
    "schema_duplicate": {
        "Keep one document and one index entry for that ID and version": [
            "The package or index lists a schema ID and version more than once"
        ],
        "Rename the component or choose another release source": [
            "The release already has version 1.0 of the new component's schema"
        ],
    },
    "schema_id_builtin": {
        "Use the built-in schema directly or publish a new ID for a different contract": [
            "The schema ID is built in"
        ],
        "Remove that document from the package": [
            "An imported package tries to supply a built-in schema"
        ],
    },
    "schema_id_outside_release": {
        "Use the release name as the ID prefix or remove the unreferenced schema": [
            "The schema ID lies outside the release namespace and no component references it"
        ],
        "Start the ID with the release name followed by a dot": [
            "The Python schema ID lacks the release name prefix"
        ],
    },
    "schema_invalid": {
        "Delete the document and install the release that provides it": [
            "A pool document is unreadable or has the wrong schema ID or version"
        ],
        "Remove the link and reinstall the affected schema packages": [
            "The pool or a pool entry is a symbolic link"
        ],
        "Use an ID made of dot-separated names": [
            "The schema ID cannot name a pool directory"
        ],
        "Correct the document or value at the reported schema pointer": [
            "The schema check failed"
        ],
    },
    "schema_not_cached": {
        "Import its release with `awere-sdk schema sync --from RELEASE_DIR`": [
            "The required schema is missing from the cache or cannot be read there"
        ],
        "Use `ID@MAJOR.MINOR`, for example `bob.chess.move@1.0`": [
            "The schema selection is not an ID and version"
        ],
    },
    "schema_python_invalid": {
        "Give each root a distinct ID or version": [
            "Two roots in the module declare the same schema"
        ],
        "Correct the Python schema classes": [
            "`awere schema check` refused the exported schemas"
        ],
        "Correct the value or the Python schema classes": [
            "The SDK cannot encode the supplied value"
        ],
    },
    "schema_unresolved": {
        "Install the release that supplies it with `awere install RELEASE_DIR`": [
            "The required schema is neither built in nor installed"
        ],
        "Declare a published version": ["The requested schema version is unpublished"],
        "Resolve the exact ID and version in the manifest": [
            "The resolved document's ID or version differs from the manifest"
        ],
    },
    "snapshot_refused": {
        "Rebind to a version that accepts it, or derive without the rejected change": [
            "The component's `restore()` refused the snapshot"
        ]
    },
    "snapshot_unavailable": {
        "Implement capture and restore in the host and declare `snapshot: true` for future runs": [
            "The component declares `snapshot: false`"
        ],
        "Use catch-up within the original run if available, or choose a checkpoint with the required state": [
            "The checkpoint has no snapshot for this component"
        ],
        "Restore another checkpoint or derive from a run export or checkpoint file that contains the missing data": [
            "The working store lacks a snapshot object",
            "The store cannot supply a file in a captured directory",
        ],
    },
    "source_link_present": {
        "Replace the link with the file or directory it names": [
            "A project path, development directory or package contains a symbolic link"
        ],
        "Include only regular files and directories": [
            "The bundle would contain a special file"
        ],
    },
    "source_mode_refused": {
        "Use `--source ROUTE=live|recorded|cached` on an eligible real route": [
            "The route or requested mode is ineligible",
            "A network package uses the route and has no logical position for a strict recording",
        ],
    },
    "source_not_recorded": {
        "Choose a source recorded in full. For a real route on rerun, derive or restore, use `--source ROUTE=live` if live access is intended": [
            "The source kept only message digests, so reply bodies are unavailable"
        ],
        "For a fresh run, choose a full recording or change the run spec to use a real route. For a recording target, choose a usable recording or change the target in the run spec": [
            "The selected source cannot supply recorded replies"
        ],
        "Use the run or import its run export": [
            "A checkpoint file has no journal or network record"
        ],
        "Record the route that instances use to reach the package": [
            "A network package used the route without a logical position for a strict recording"
        ],
    },
    "source_reserved_name": {
        "Rename that entry": [
            "An entry under `src/` uses a name reserved by the bundle",
            "The project name would create the reserved package `awere_sdk`",
        ],
        "Remove the file. Packing writes the manifest and takes scenarios from `conformance.py` at the project root": [
            "The source tree contains a package file"
        ],
    },
    "task_diverged": {
        "Restore with the code that made the checkpoint or derive from a checkpoint between tasks": [
            "Re-executing the handler changed its effects before a pending await"
        ],
        "Make requests depend on the trigger and state. Omit volatile fields with the route's `match_ignore` or derive from a checkpoint between tasks": [
            "The task's network calls on restore differ from the original calls"
        ],
    },
    "task_mode_changed": {
        "Restore with compatible task concurrency or choose a checkpoint between tasks": [
            "The snapshot has open concurrent tasks and the new component runs tasks serially",
            "The snapshot has queued serial triggers and the new component runs tasks concurrently",
        ]
    },
    "traffic_after_closed": {PROTOCOL_FIX: ["The peer sent traffic after `closed`"]},
    "unchanged_invalid": {
        "Use `unchanged` only for an entry with the same ID in the baseline snapshot": [
            "The host marked an entry unchanged without a baseline",
            "The baseline lacks the entry",
            "The baseline has another entry ID",
        ]
    },
    "version_unsupported": {
        "Write the supported version named in the refusal": [
            "An authored document uses a version this release cannot read"
        ],
        "Read it with the release that wrote it": [
            "Recorded data uses another format version"
        ],
        "Rerun to produce current SDK state": ["The SDK state is incompatible"],
        "Use a launcher that writes the supported bootstrap version": [
            "The bootstrap version is incompatible"
        ],
        "Use hosts and a framework that share a protocol version": [
            "The hosts and framework have no common protocol version"
        ],
        "Install matching versions of `awere` and `awere-sdk`": [
            "A recognized CLI document declares a version the SDK cannot read"
        ],
        "Wait for its processes to end before removing the obsolete scratch directory and rerunning": [
            "The workspace ownership marker is obsolete"
        ],
    },
    "want_scope_invalid": {
        PROTOCOL_FIX: [
            "A `want` answering an `offer` lists digests outside that offer",
            "The host requests an empty object",
            "The host requests an object never referenced to it",
        ]
    },
    "welcome_invalid": {
        PROTOCOL_FIX: [
            "The response to `hello` is not the expected `welcome`",
            "A bound is below 1",
            "A selected feature was never offered or requires a later minor version",
            "The limits exceed the host's maxima or fall below the floors in S5 5.6",
        ]
    },
}
