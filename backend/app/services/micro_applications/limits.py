"""Platform limits of the `ics.microapp/v1alpha1` contract."""

# Platform limits of the v1alpha1 contract; a manifest may request less, never more.
LIMITS: dict[str, int] = {
    "max_files": 500,
    # Everything outside public/ (manifest, handlers, seeds, sources).
    "max_package_bytes": 5 * 1024 * 1024,
    # Static files of the page (public/): maps, images, fonts, bundled
    # libraries. They count against the owner's storage quota like any file.
    "max_public_bytes": 64 * 1024 * 1024,
    "max_handler_bytes": 256 * 1024,
    "max_collections": 20,
    "max_fields_per_collection": 40,
    "max_indexes_per_collection": 8,
    "max_endpoints": 30,
    "max_json_field_bytes": 65536,
    "max_string_length": 100_000,
    "max_decimal_precision": 38,
    "wall_ms": 5000,
    "max_db_calls": 20,
    "max_response_bytes": 262_144,
    "js_cpu_ms": 1000,
    "guest_heap_bytes": 32 * 1024 * 1024,
    "min_idle_seconds": 60,
    "max_idle_seconds": 3600,
    "realtime_max_channels": 20,  # realtime (ADR-0032): enforced by the broker
    "realtime_message_bytes": 64 * 1024,
    "realtime_max_message_bytes": 128 * 1024,
    "realtime_messages_per_second": 30,
    "realtime_message_burst": 60,
    "realtime_sockets_per_person": 20,
    "realtime_subscriptions_per_socket": 50,
}
